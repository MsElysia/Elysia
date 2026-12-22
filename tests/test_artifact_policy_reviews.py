"""Real approval route and persisted review/approval stores; entire root policy."""
import json

from artifact_policy_harness import artifact_sandbox, delta, manifest, post_ui, ui_module
from project_guardian.approval_store import ApprovalStore
from project_guardian.review_queue import ReviewQueue


class TestArtifactPolicyReviews:
    def test_approve_changes_only_approval_store_and_queue_status(self, artifact_sandbox, monkeypatch):
        root, project, reports, _ = artifact_sandbox
        queue_path = reports / "review_queue.jsonl"
        store_path = reports / "approval_store.json"
        queue = ReviewQueue(queue_file=queue_path)
        store = ApprovalStore(store_file=store_path)
        context = {"example": True, "component": "SubprocessRunner", "action": "subprocess_execution"}
        request_id = queue.enqueue("SubprocessRunner", "subprocess_execution", context)
        pending = queue.get_request(request_id)
        assert pending.status == "pending"
        assert pending.context == context
        assert not store.is_approved(request_id, context=context)
        before = manifest(root)
        ui = ui_module(monkeypatch, project, queue, store)
        rejected = post_ui(ui, f"/reviews/{request_id}/approve", data={"approver": " "})
        assert rejected.status_code == 400
        assert manifest(root) == before
        response = post_ui(ui, f"/reviews/{request_id}/approve", data={"approver": "tester", "notes": "ok"})
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "approved"
        after = manifest(root)
        assert delta(before, after) == {
            "project/REPORTS/review_queue.jsonl", "project/REPORTS/approval_store.json",
            "project/REPORTS/approval_store.json.approval.lock",
        }
        rows = [json.loads(line) for line in queue_path.read_text().splitlines()]
        assert len(rows) == 2
        assert rows[0]["status"] == "pending" and rows[1]["status"] == "approved"
        assert rows[0]["request_id"] == rows[1]["request_id"] == request_id
        reloaded_queue = ReviewQueue(queue_file=queue_path)
        reloaded_store = ApprovalStore(store_file=store_path)
        approved = reloaded_queue.get_request(request_id)
        assert approved.context == context
        assert approved.approver == "tester" and approved.notes == "ok"
        assert reloaded_store.is_approved(request_id, context=context)
        assert not reloaded_store.is_approved(request_id, context={**context, "example": False})
        assert not reloaded_store.is_approved("unknown", context=context)
        assert not reloaded_queue.update_status(request_id, "denied")
        assert not reloaded_store.approve(request_id, context={**context, "example": False})
        retry = post_ui(ui, f"/reviews/{request_id}/approve", data={"approver": "tester"})
        assert retry.status_code == 400
        assert manifest(root) == after
