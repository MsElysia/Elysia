"""Unresolved execution journals fence fresh same-ID work, not committed replay."""
import json
from pathlib import Path

import pytest

from project_guardian import conversation_continuity as cc
from project_guardian import local_memory_chat as chat
from project_guardian import local_documents_search as docs
from project_guardian.contained_startup import build_contained_startup_config
from test_conversation_identity_gate import initialized
from test_control_panel_restricted_runtime import _auth, _panel, _memory
from test_conversation_store_containment import snapshot
from test_checkpoint_content_commitment import seed
from test_checkpoint_identity_retry_fence import ARGS
from test_document_task_execution import _seed_docs_bound

EID = "exec_000000000000d003"
OTHER = "exec_000000000000d004"
ERROR = "unresolved pending execution state; execution refused"
MARKER = "synthetic private journal contents"


def restart(tmp_path):
    root = tmp_path / "contained"
    return _panel(_memory(root / "memory.json"),
                  config=build_contained_startup_config(root))


def calculator_spy(monkeypatch):
    real = chat.calculate_local
    calls = []
    def calculate(*args, **kwargs):
        calls.append(True)
        return real(*args, **kwargs)
    monkeypatch.setattr(chat, "calculate_local", calculate)
    return calls


def execute(panel, cid, sid, rev, eid=EID, **overrides):
    body = {"expected_revision": rev, "execution_id": eid,
            "authorize_calculator": True, "authorize_record_completion": True}
    body.update(overrides)
    return panel.app.test_client().post(
        f"/api/conversations/{cid}/task-steps/{sid}/execute",
        headers=_auth(panel), json=body)


def refused(res):
    assert res.status_code == 400, res.get_json()
    body = res.get_json()
    assert body["error"] == ERROR
    assert (body["success"], body["saved"], body["executed"]) == (False, False, False)
    assert MARKER not in res.get_data(as_text=True)


@pytest.mark.parametrize("fault", ["duplicate", "digest"])
def test_real_checkpoint_fault_restart_no_repeat(initialized, tmp_path, monkeypatch, fault):
    panel, store, a, b = initialized
    cp, sid = seed(store, a, "execute")
    path = store._checkpoint_path(a)
    predecessor = path.read_bytes()
    calls = calculator_spy(monkeypatch)
    real = cc.os.replace
    faults = []
    def replace(src, dst, *args, **kwargs):
        result = real(src, dst, *args, **kwargs)
        if Path(dst) == path and not faults:
            payload = json.loads(path.read_bytes())
            if fault == "duplicate":
                raw = '{"reason":{"nested":[{"x":0,"x":1}]},' + json.dumps(payload)[1:]
                assert json.loads(raw) == payload
            else:
                payload["objective"] = MARKER
                raw = json.dumps(payload)
            path.write_text(raw, encoding="utf-8")
            faults.append(True)
        return result
    monkeypatch.setattr(cc.os, "replace", replace)
    feedback = store.outcome_store.path.read_bytes()
    res = execute(panel, a, sid, cp["revision"])
    assert res.status_code == 400 and "recoverable execution_id=" in res.get_json()["error"]
    journal = store._conv_dir(a) / f"{EID}.pending.json"
    assert json.loads(journal.read_bytes())["receipt"]["verified"] is True
    assert calls == faults == [True]
    assert path.read_bytes() == predecessor
    assert store.outcome_store.path.read_bytes() == feedback
    before = snapshot(tmp_path)
    refused(execute(restart(tmp_path), a, sid, cp["revision"]))
    assert calls == [True]
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("suffix,content", [
    (".pending.json", b""),
    (".pending.json", b"not JSON " + MARKER.encode()),
    (".pending.json", b'{"receipt":{"verified":false}}'),
    (".pending.json", b'{"step_id":"step_000000000000","receipt":{"verified":true}}'),
    (".pending.json.tmp", b""),
    (".pending.json.tmp", MARKER.encode()),
])
def test_same_id_residue_another_bound_step(initialized, tmp_path, monkeypatch, suffix, content):
    panel, store, a, b = initialized
    task = store.commit_operator_task_state(a, expected_revision=0,
        outstanding_steps=["First calculation", "Other calculation"])
    first, other = [step["step_id"] for step in task["conversation"]["task_steps"]]
    store.bind_operator_step(a, step_id=first, expected_revision=1,
                             capability="calculator.labor", arguments=ARGS)
    bound = store.bind_operator_step(a, step_id=other, expected_revision=2,
                                     capability="calculator.labor", arguments=ARGS)
    rev = bound["checkpoint"]["revision"]
    journal = store._conv_dir(a) / (EID + suffix)
    journal.write_bytes(content)
    calls = calculator_spy(monkeypatch)
    before = snapshot(tmp_path)
    refused(execute(panel, a, other, rev))
    assert not calls and snapshot(tmp_path) == before
    denied = execute(panel, a, other, rev, OTHER, authorize_calculator=False)
    assert denied.status_code == 403 and not calls and snapshot(tmp_path) == before
    fresh = execute(panel, a, other, rev, OTHER)
    assert fresh.status_code == 200 and fresh.get_json()["verified"] is True
    assert calls == [True] and journal.read_bytes() == content


def test_document_search_fenced_before_search(initialized, tmp_path, monkeypatch):
    panel, store, a, b = initialized
    folder = tmp_path / "estimates"
    folder.mkdir()
    (folder / "paint-estimate-duration.md").write_text(
        "Duration exterior paint: USD 482.50", encoding="utf-8")
    cid, sid, rev = _seed_docs_bound(store, folder)
    journal = store._conv_dir(cid) / f"{EID}.pending.json"
    journal.write_text(MARKER, encoding="utf-8")
    calls = []
    real = docs.search_local_documents
    def search(*args, **kwargs):
        calls.append(True)
        return real(*args, **kwargs)
    monkeypatch.setattr(docs, "search_local_documents", search)
    options = {"authorize_calculator": False, "authorize_documents_search": True,
               "documents_folder": str(folder)}
    before = snapshot(tmp_path)
    refused(execute(panel, cid, sid, rev, **options))
    assert not calls and snapshot(tmp_path) == before
    fresh = execute(panel, cid, sid, rev, OTHER, **options)
    assert fresh.status_code == 200 and fresh.get_json()["verified"]
    assert calls and journal.read_text() == MARKER


def test_committed_and_historical_feedback_replay_with_residue(initialized, tmp_path, monkeypatch):
    panel, store, a, b = initialized
    cp, sid = seed(store, a, "execute")
    rev = cp["revision"]
    calls = calculator_spy(monkeypatch)
    # Fail only the feedback write, so completion and receipt are durable.
    real = cc.os.replace
    feedback = store.outcome_store.path
    def replace(src, dst, *args, **kwargs):
        if Path(dst) == feedback:
            raise OSError("synthetic feedback interruption")
        return real(src, dst, *args, **kwargs)
    with monkeypatch.context() as m:
        m.setattr(cc.os, "replace", replace)
        first = execute(panel, a, sid, rev)
    assert first.status_code == 200 and first.get_json()["outcome_feedback_status"] == "pending"
    journal = store._conv_dir(a) / f"{EID}.pending.json"
    residue = journal.with_suffix(".json.tmp")
    journal.write_bytes(b"")
    residue.write_text(MARKER, encoding="utf-8")
    panel = restart(tmp_path)
    before = snapshot(tmp_path)
    assert execute(panel, a, sid, rev, authorize_calculator=False).status_code == 403
    assert snapshot(tmp_path) == before
    with monkeypatch.context() as m:
        m.setattr(cc.os, "replace", replace)
        retry = execute(panel, a, sid, rev)
    assert retry.status_code == 200 and retry.get_json()["idempotent"]
    assert retry.get_json()["receipt"] == first.get_json()["receipt"]
    assert calls == [True] and journal.read_bytes() == b"" and residue.read_text() == MARKER
    reopened = panel._conversation_store()
    advanced = reopened.commit_operator_task_state(a, expected_revision=rev+1,
                                                     next_safe_action="Review other work")
    current = advanced["checkpoint"]["revision"]
    before = snapshot(tmp_path)
    denied = execute(panel, a, sid, current, authorize_calculator=False,
                     recover_calculator_feedback_only=True)
    assert denied.status_code == 403 and snapshot(tmp_path) == before
    recovered = execute(restart(tmp_path), a, sid, current,
                        recover_calculator_feedback_only=True)
    assert recovered.status_code == 200 and recovered.get_json()["idempotent"]
    assert recovered.get_json()["executed"] is False
    assert recovered.get_json()["outcome_feedback_status"] == "recorded"
    assert recovered.get_json()["receipt"] == first.get_json()["receipt"]
    assert calls == [True] and journal.read_bytes() == b"" and residue.read_text() == MARKER


@pytest.mark.parametrize("fault", ["unavailable", "directory", "link"])
def test_unsafe_pending_identity_refuses_without_tool(initialized, tmp_path, monkeypatch, fault):
    panel, store, a, b = initialized
    cp, sid = seed(store, a, "execute")
    path = store._conv_dir(a) / f"{EID}.pending.json.tmp"
    calls = calculator_spy(monkeypatch)
    if fault == "directory":
        path.mkdir()
    elif fault == "link":
        target = tmp_path / "synthetic-target"
        target.write_text(MARKER, encoding="utf-8")
        try:
            path.symlink_to(target)
        except (OSError, NotImplementedError):
            pytest.skip("symlink creation unavailable")
    before = snapshot(tmp_path)
    with monkeypatch.context() as m:
        if fault == "unavailable":
            real = Path.lstat
            def lstat(self):
                if self == path:
                    raise PermissionError(MARKER)
                return real(self)
            m.setattr(Path, "lstat", lstat)
        res = execute(panel, a, sid, cp["revision"])
    assert res.status_code == 400
    assert res.get_json()["error"] == "Unsafe or unavailable conversation storage path"
    assert MARKER not in res.get_data(as_text=True)
    assert not calls and snapshot(tmp_path) == before
