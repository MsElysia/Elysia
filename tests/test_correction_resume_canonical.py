"""Regression for transitive correction and explicit recovery across processes."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import ModuleType


class OfflineDraft:
    model = "offline"

    def generate(self, *args, **kwargs):
        # Exercise the host's deterministic fallback.
        return "{}"


def observe(root, phase):
    # Import only the components under test in a short-lived child process.
    # Avoid bringing up GuardianCore through the package initializer.
    repo = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(repo))
    package = ModuleType("project_guardian")
    package.__path__ = [str(repo / "project_guardian")]
    sys.modules["project_guardian"] = package
    from project_guardian.conversation_continuity import (
        ConversationStore, resolve_conversation_root,
    )
    from project_guardian.local_documents_search import folder_fingerprint

    store = ConversationStore(resolve_conversation_root(root))
    folder = root / "files"
    state = root / "probe.json"
    if phase == "create":
        folder.mkdir()
        cid = store.create(objective="Plan a conference")["conversation_id"]
        labels = ["Read travel", "Read lodging", "Add expenses", "Draft summary"]
        result = store.commit_operator_task_state(
            cid, expected_revision=0, outstanding_steps=labels, next_safe_action=labels[0]
        )
        ids = [s["step_id"] for s in result["conversation"]["task_steps"]]
        state.write_text(json.dumps([cid, ids]), encoding="utf-8")
    else:
        cid, ids = json.loads(state.read_text(encoding="utf-8"))
    travel, lodging, total, draft = ids

    def revision():
        return store.get(cid)["checkpoint_revision"]

    def execute(step, capability, arguments, **permissions):
        store.bind_operator_step(
            cid, step_id=step, expected_revision=revision(),
            capability=capability, arguments=arguments,
        )
        store.execute_verified_bound_step(
            cid, step_id=step, expected_revision=revision(),
            authorize_record_completion=True, **permissions,
        )

    def read_amount(step, name, amount):
        path = folder / (name + ".txt")
        path.write_text(f"{name.title()} USD {amount}", encoding="utf-8")
        execute(step, "local.documents.search", {
            "query": name, "min_matches": 1, "required_substring": str(amount),
            "expected_relative_path": path.name, "folder_label": folder.name,
            "folder_fingerprint": folder_fingerprint(str(folder)),
        }, authorize_documents_search=True, documents_folder=str(folder))

    if phase == "create":
        read_amount(travel, "travel", 120)
        read_amount(lodging, "lodging", 80)
        execute(total, "compose.aggregate_usd", {
            "source_step_ids": [travel, lodging],
            "component_labels": ["travel", "lodging"],
        }, authorize_compose_aggregate=True)
        execute(draft, "compose.synthesize", {
            "evidence_step_ids": [lodging], "aggregate_step_id": total, "mode": "summary",
        }, authorize_compose_synthesize=True, draft_model=OfflineDraft())
    elif phase == "correct":
        store.reopen_operator_step(cid, step_id=travel, expected_revision=revision())
        read_amount(travel, "travel", 150)

    elif phase == "aggregate":
        try:
            store.execute_verified_bound_step(
                cid, step_id=draft, expected_revision=revision(),
                authorize_record_completion=True, authorize_compose_synthesize=True,
                draft_model=OfflineDraft(),
            )
        except ValueError as exc:
            assert "upstream" in str(exc), str(exc)
        else:
            raise AssertionError("premature draft was accepted")
        store.execute_verified_bound_step(
            cid, step_id=total, expected_revision=revision(),
            authorize_record_completion=True, authorize_compose_aggregate=True,
        )
    elif phase == "draft":
        store.execute_verified_bound_step(
            cid, step_id=draft, expected_revision=revision(),
            authorize_record_completion=True, authorize_compose_synthesize=True,
            draft_model=OfflineDraft(),
        )

    current = store.get(cid)
    print(json.dumps({
        "phase": phase,
        "next": current["next_safe_action"],
        "outstanding": current["outstanding_steps"],
        "draft_stale": bool((current.get("estimate_draft") or {}).get("stale")),
        "draft_approved": (current.get("estimate_draft") or {}).get("approved"),
        "bundle_stale": bool((current.get("estimate_bundle") or {}).get("stale")),
        "subtotal": (current.get("estimate_bundle") or {}).get("subtotal_usd"),
        "completed": current.get("completed_work"),
        "lodging_receipt": current["task_steps"][1].get("execution_receipt_id"),
        "steps": [{
            "name": step["description"],
            "status": step["status"],
            "stale": (step.get("result_reference") or {}).get("stale"),
            "met": store.evaluate_bound_step(
                cid, step_id=step["step_id"]
            )["evaluation"]["met"],
        } for step in current["task_steps"]],
    }))


def test_correction_resume():
    with tempfile.TemporaryDirectory() as scratch:
        def run(stage):
            result = subprocess.run(
                [sys.executable, "-B", str(Path(__file__).resolve()), scratch, stage],
                check=True, capture_output=True, text=True,
            )
            return json.loads(result.stdout.strip().splitlines()[-1])

        initial = run("create")
        assert initial["subtotal"] == "200.00"
        assert initial["outstanding"] == []
        run("correct")
        resumed = run("resume")
        assert resumed["next"] == "Add expenses"
        assert resumed["outstanding"] == ["Add expenses", "Draft summary"]
        assert resumed["draft_stale"] and resumed["bundle_stale"]
        assert resumed["lodging_receipt"] == initial["lodging_receipt"]
        assert resumed["steps"][1]["met"]
        assert not resumed["steps"][2]["met"] and not resumed["steps"][3]["met"]
        assert "Add expenses" not in resumed["completed"]
        assert "Draft summary" not in resumed["completed"]
        run("aggregate")
        aggregate = run("resume")
        assert aggregate["subtotal"] == "230.00" and not aggregate["bundle_stale"]
        assert aggregate["next"] == "Draft summary"
        assert aggregate["outstanding"] == ["Draft summary"]
        assert aggregate["draft_stale"]
        run("draft")
        final = run("resume")
        assert final["outstanding"] == []
        assert final["next"] == "No outstanding steps"
        assert not final["draft_stale"] and final["draft_approved"] is False
        assert final["lodging_receipt"] == initial["lodging_receipt"]


if __name__ == "__main__":
    if len(sys.argv) == 3:
        observe(Path(sys.argv[1]), sys.argv[2])
    else:
        test_correction_resume()
