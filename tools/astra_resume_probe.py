"""Offline observation of a correction across process restarts. See docs/ASTRA.md.

Run as a standalone script. No provider, HTTP, UI, or installed application.
Exit success means the probe ran. Inspect the observed states for correctness.
"""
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

    current = store.get(cid)
    print(json.dumps({
        "phase": phase,
        "next": current["next_safe_action"],
        "outstanding": current["outstanding_steps"],
        "draft_stale": (current.get("estimate_draft") or {}).get("stale"),
        "steps": [{
            "name": step["description"],
            "status": step["status"],
            "stale": (step.get("result_reference") or {}).get("stale"),
            "met": store.evaluate_bound_step(
                cid, step_id=step["step_id"]
            )["evaluation"]["met"],
        } for step in current["task_steps"]],
    }))


if __name__ == "__main__":
    # All writable paths originate in this disposable directory.
    with tempfile.TemporaryDirectory() as scratch:
        for stage in ("create", "correct", "resume"):
            subprocess.run(
                [sys.executable, "-B", "-c",
                 "from astra_resume_probe import observe, Path; import sys; "
                 "observe(Path(sys.argv[1]), sys.argv[2])", scratch, stage],
                cwd=Path(__file__).resolve().parent, check=True,
            )
