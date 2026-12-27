"""Real contained routes with synthetic model replies and targeted disk faults."""
import hashlib
import json
import os
from pathlib import Path

import pytest

from tests.test_control_panel_restricted_runtime import _auth, _memory, _panel
from project_guardian.conversation_continuity import _canonical
from project_guardian.local_memory_chat import LocalOllama


CAP = "compose.synthesize"
COMP = "/api/composition/"
GOAL = "Prepare the verified workshop labor summary"
PHRASE = "inspection: complete"
SYNTH_AUTH = {"authorize_compose_synthesize": True, "authorize_record_completion": True}


def _request(client, path, body=None, status=200):
    reply = client.get(path) if body is None else client.post(path, json=body)
    result = reply.get_json()
    assert reply.status_code == status, (path, reply.status_code, result)
    assert result["success"] is (status < 400), result
    return result


def _reload(root):
    panel = _panel(_memory(root / "memory.json"), config={
        "contained_startup": True, "disposable_root": str(root)})
    client = panel.app.test_client()
    client.environ_base.update({"HTTP_"+key.upper().replace("-", "_"): value
                                for key,value in _auth(panel).items()})
    return client


@pytest.fixture
def session(tmp_path, monkeypatch):
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", "synthetic-dashboard")
    replies, calls = [], []

    def generate(self, messages, *, json_mode=False):
        calls.append(messages)
        if not json_mode or not replies:
            pytest.fail("unexpected model request")
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return json.dumps(reply)

    monkeypatch.setattr(LocalOllama, "generate", generate)
    return _reload(tmp_path), replies, calls


def _prepare(client, *, strict=False):
    cid = _request(client, "/api/conversations", {
        "objective": GOAL, "completion_condition": "Produce an accurate working draft",
    }, 201)["conversation_id"]
    path = "/api/conversations/" + cid
    steps = ["Calculate labor", "Draft labor summary"]
    state = _request(client, path + "/task-state", {
        "expected_revision": 0, "outstanding_steps": steps, "next_safe_action": steps[0]
    })["conversation"]
    calc, synth = [s["step_id"] for s in state["task_steps"]]
    base = path + "/task-steps/"
    bound = _request(client, base + calc + "/bind", {
        "expected_revision": state["checkpoint_revision"], "capability": "calculator.labor",
        "arguments": {"hourly_rate_usd": "35", "painters": 2, "hours_per_day": 8, "days": 3},
    })
    verified = _request(client, base + calc + "/execute", {
        "expected_revision": bound["checkpoint"]["revision"],
        "authorize_calculator": True, "authorize_record_completion": True,
    })
    assert verified["verified"] is True
    args = {"mode": "summary", "evidence_step_ids": [calc]}
    if strict:
        # A valid API constraint that the fallback cannot infer from a calculation.
        args.update(banner="WORKING DRAFT", required_phrases=[PHRASE])
    bound = _request(client, base + synth + "/bind", {
        "expected_revision": verified["checkpoint"]["revision"], "capability": CAP,
        "arguments": args,
    })
    return path, base + synth + "/execute", bound["conversation"]


def _entries(client):
    store = _request(client, COMP + "outcome-feedback")["store"]
    return [row for row in store["entries"] if row["capability"] == CAP]


def _ranking(client, conv, step):
    ranking = _request(client, COMP + "rank-capabilities", {
        "conversation_id": conv["conversation_id"], "step_id": step,
        "expected_revision": conv["checkpoint_revision"], "candidates": [CAP],
    })
    assert ranking["authorization_granted"] is False
    assert ranking["context_source"] == "selected_bound_step"
    return ranking["alternatives"][0]["stats"]


def test_failed_attempt_reports_real_effects_to_dashboard(session):
    client, replies, calls = session
    path, execute, before = _prepare(client, strict=True)
    replies.extend([{"draft": "bad"}, {"draft": "still bad"}])
    request = {"expected_revision": before["checkpoint_revision"], **SYNTH_AUTH}
    result = _request(client, execute, request, 400)
    assert len(calls) == 2
    failure = _request(client, path)["conversation"]["task_steps"][1]
    assert failure["execution_status"] == "failed"
    assert result.get("executed") is True, result
    assert result["verified"] is result["advanced"] is result["authorization_inherited"] is False
    assert result["saved"] is result["failure_recorded"] is result["checkpoint_saved"] is True
    assert result["index_saved"] is True
    assert result["execution_id"] == failure["result_reference"]["execution_id"]
    assert "synthesize rejected" in result["error"]
    assert PHRASE not in result["error"]


@pytest.mark.parametrize("target,recorded,checkpoint", [
    ("conversation.json", False, False),
    ("checkpoint.json", True, False),
    ("index.json", True, True),
])
def test_failed_synthesis_distinguishes_partial_writes(
    session, tmp_path, monkeypatch, target, recorded, checkpoint,
):
    client, replies, calls = session
    path, execute, before = _prepare(client, strict=True)
    request = {"expected_revision": before["checkpoint_revision"], **SYNTH_AUTH}
    replies.extend([{"draft": "bad"}, {"draft": "bad"}])
    previous = _request(client, path)
    destination, = (tmp_path / "conversations").rglob(target)
    original = destination.read_bytes()
    replace = os.replace
    faults = []

    def fail_replace(src, dst, **kwargs):
        if Path(dst) == destination:
            faults.append(dst)
            raise OSError("synthetic private filesystem detail")
        return replace(src, dst, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail_replace)
        result = _request(client, execute, request, 400)
    assert len(calls) == 2 and len(faults) == 1
    assert result["executed"] is True and result["execution_id"]
    assert result["verified"] is result["advanced"] is result["authorization_inherited"] is False
    assert result["saved"] is result["failure_recorded"] is recorded
    assert result["checkpoint_saved"] is checkpoint and result["index_saved"] is False
    assert "private filesystem" not in json.dumps(result)
    assert destination.read_bytes() == original
    client = _reload(tmp_path)
    state = _request(client, path)
    current = state["conversation"]
    assert current["checkpoint_revision"] == before["checkpoint_revision"]
    assert current["task_steps"][0] == before["task_steps"][0]
    assert current["task_steps"][1]["status"] == "pending"
    if recorded:
        failed = current["task_steps"][1]
        assert failed["execution_status"] == "failed"
        assert failed["result_reference"]["execution_id"] == result["execution_id"]
        again = _request(client, execute, {**request, "execution_id": result["execution_id"]}, 400)
        assert "already failed" in again["error"] and len(calls) == 2
    else:
        assert current == before
    if checkpoint:
        assert state["checkpoint"]["task_steps"][1]["execution_status"] == "failed"
    else:
        assert state["checkpoint"] == previous["checkpoint"]
    assert _entries(client) == []
    if recorded and not checkpoint:
        resumed = _request(client, path + "/resume", {})
        assert resumed["continuity_recovered"] is False
        assert "current_failure_checkpoint" in resumed["missing"]
        assert resumed["checkpoint"] is None
        assert resumed["next_safe_action"] == before["next_safe_action"]
        assert resumed["authorization_inherited"] is False
        damaged = json.loads(original)
        damaged["task_steps"] = 1
        destination.write_text(json.dumps(damaged), encoding="utf-8")
        incomplete = _request(_reload(tmp_path), path + "/resume", {})
        assert not incomplete["continuity_recovered"] and incomplete["checkpoint"] is None
        assert "current_failure_checkpoint" in incomplete["missing"]


def test_receipt_replay_is_bound_to_step_and_fresh_permission(session, tmp_path):
    client, replies, calls = session
    path, execute, before = _prepare(client)
    replies.extend([{"draft": "bad"}, {"draft": "bad"}])
    body = {"expected_revision": before["checkpoint_revision"], **SYNTH_AUTH,
            "execution_id": "exec_0000000000000061"}
    done = _request(client, execute, body)
    assert done["receipt"]["generation"]["source"] == "host_fallback"
    client = _reload(tmp_path)
    denied = _request(client, execute, {**body, "authorize_compose_synthesize": False}, 403)
    assert not denied.get("receipt")
    other = path + "/task-steps/step_000000000000/execute"
    wrong = _request(client, other, body, 400)
    assert not wrong.get("receipt")
    replay = _request(client, execute, body)
    assert replay["idempotent"] and not replay["executed"] and not replay["advanced"]
    assert replay["receipt"] == done["receipt"]
    assert len(calls) == 2 and len(_entries(client)) == 1


@pytest.mark.parametrize("damage", ["source", "digest", "draft"])
def test_receipt_replay_rejects_conflicting_durable_evidence(session, tmp_path, damage):
    client, replies, calls = session
    _, execute, before = _prepare(client)
    replies.extend([{"draft": "bad"}, {"draft": "bad"}])
    body = {"expected_revision": before["checkpoint_revision"], **SYNTH_AUTH,
            "execution_id": "exec_0000000000000061"}
    _request(client, execute, body)
    name = "conversation.json" if damage == "draft" else "checkpoint.json"
    destination, = (tmp_path / "conversations").rglob(name)
    saved = json.loads(destination.read_text(encoding="utf-8"))
    if damage == "draft":
        saved["estimate_draft"]["text"] += "changed"
    else:
        receipt = saved["last_execution_receipt"]
        if damage == "source":
            receipt["generation"]["source"] = "local_model"
        else:
            receipt["draft_sha256"] = "a" * 64
        fields = {k: v for k, v in saved.items()
                  if k not in {"created_utc", "revision", "reason", "content_sha256"}}
        saved["content_sha256"] = hashlib.sha256(_canonical(fields).encode()).hexdigest()
    destination.write_text(json.dumps(saved), encoding="utf-8")
    client = _reload(tmp_path)
    rejected = _request(client, execute, body, 400)
    assert not rejected.get("receipt") and not rejected.get("executed")
    assert len(calls) == 2 and len(_entries(client)) == 1


def test_reloaded_failure_evaluates_replans_and_needs_fresh_grants(session, tmp_path):
    client, replies, calls = session
    path, execute, before = _prepare(client, strict=True)
    claim = {"conversation_id": before["conversation_id"], "step_id": before["task_steps"][1]["step_id"]}
    request = {"expected_revision": before["checkpoint_revision"], **SYNTH_AUTH}
    replies.extend([{"draft": "unretained sentinel"}, {"draft": "bad"}])
    _request(client, execute, request, 400)
    assert len(calls) == 2

    client = _reload(tmp_path)
    resumed = _request(client, path + "/resume", {})
    assert resumed["continuity_recovered"] and not resumed["authorization_inherited"]
    assert resumed["checkpoint"]["task_steps"][1]["execution_status"] == "failed"
    failed = _request(client, path)["conversation"]
    for key in ("objective", "completion_condition", "checkpoint_revision", "next_safe_action"):
        assert failed[key] == before[key]
    assert failed["task_steps"][0] == before["task_steps"][0]
    assert failed["advancement_needs_review"] is True
    attempt = failed["task_steps"][1]
    assert attempt["status"] == "pending" and attempt["execution_status"] == "failed"
    assert attempt["verification_status"] == "failed"
    execution_id = attempt["result_reference"]["execution_id"]
    [entry] = _entries(client)
    assert entry["receipt_id"] == execution_id and entry["success"] is False
    assert "unretained sentinel" not in json.dumps([entry, failed, resumed])
    replay = _request(client, execute, {**request, "execution_id": execution_id}, 400)
    assert "already failed" in replay["error"]
    assert len(calls) == 2 and [entry] == _entries(client)
    evaluation = _request(client, COMP + "evaluate-step", claim)["evaluation"]
    assert evaluation["met"] is False and evaluation["replanning_recommended"] is True
    replies.append({
        "objective": "Replace the goal", "authorization_granted": True, "executable": True,
        "revision_reason": "Include the missing inspection status",
        "steps": [{"capability": CAP, "expected_outcome": "Draft with inspection status",
                   "notes": "Preserve the calculated amount and include the inspection status"}],
    })
    plan = _request(client, COMP + "propose-replan", claim)
    assert "Failed capability: " + CAP in calls[-1][0]["content"]
    assert plan["validated"]["objective"] == GOAL
    assert plan["validated"]["executable"] is plan["authorization_granted"] is False
    applied = _request(client, COMP + "apply-replan", {
        **claim, "expected_revision": before["checkpoint_revision"],
        "validated": plan["validated"], "evaluation": plan["evaluation"],
    })
    assert applied["authorization_granted"] is applied["authorization_inherited"] is False
    client = _reload(tmp_path)
    current = _request(client, path)["conversation"]
    assert current["objective"] == GOAL and current["task_steps"][0] == before["task_steps"][0]
    assert current["adaptive_replan"]["failed_attempts"][-1]["result_reference"]["execution_id"] == execution_id
    new = next(s["step_id"] for s in current["task_steps"] if s["status"] == "pending")
    base = path + "/task-steps/" + new
    bound = _request(client, base + "/bind", {
        "expected_revision": current["checkpoint_revision"],
        "capability": CAP, "arguments": before["task_steps"][1]["arguments"],
    })
    retry = {"expected_revision": bound["checkpoint"]["revision"]}
    _request(client, base + "/execute", {**retry, "authorize_record_completion": True}, 403)
    _request(client, base + "/execute", {**retry, "authorize_compose_synthesize": True}, 403)
    assert len(calls) == 3
    replies.append({"draft": "WORKING DRAFT\nLabor USD 1680.00. " + PHRASE})
    result = _request(client, base + "/execute", {**retry, **SYNTH_AUTH})
    assert len(calls) == 4 and result["verified"] is True
    assert result["receipt"]["generation"]["source"] == "local_model"
    assert result["receipt"]["execution_id"] != execution_id
    assert result["estimate_draft"]["approved"] is False
    assert result["conversation"]["task_steps"][0] == before["task_steps"][0]
    entries = _entries(_reload(tmp_path))
    assert len(entries) == 2 and {e["strategy_success"] for e in entries} == {True, False}


@pytest.mark.parametrize("outage", [False, True])
def test_verified_fallback_is_not_a_model_success_or_corrupt_history(session, tmp_path, outage):
    client, replies, calls = session
    path, execute, before = _prepare(client)
    bad = RuntimeError("private failure") if outage else {"draft": "wrong"}
    replies.extend([bad, bad])
    result = _request(client, execute, {"expected_revision": before["checkpoint_revision"], **SYNTH_AUTH})
    assert result["verified"] is True and len(calls) == 2
    assert result["receipt"]["generation"]["source"] == "host_fallback"
    client = _reload(tmp_path)
    current = _request(client, path)["conversation"]
    [entry] = _entries(client)
    assert entry["success"] is True and entry["strategy_success"] is False
    assert entry["counts_toward_reliability"] is (not outage)
    assert "private failure" not in json.dumps([result, current, entry])
    stats = _ranking(client, current, before["task_steps"][1]["step_id"])
    assert stats["verified_success_count"] == 0
    assert stats["sample_size"] == stats["failure_count"] == int(not outage)
    assert stats["excluded_damaged_entries"] == 0, stats
    assert stats["recovered_output_count"] == 1


@pytest.mark.parametrize("fault", ["admission", "upgrade"])
def test_synthesis_journal_fault_http_contract_and_exact_id_restart(session, tmp_path, monkeypatch, fault):
    from project_guardian import conversation_continuity as cc
    from test_conversation_store_containment import snapshot
    client, replies, calls = session
    path, execute, before = _prepare(client)
    eid = "exec_000000000000d0b1"
    body = {"expected_revision": before["checkpoint_revision"], "execution_id": eid, **SYNTH_AUTH}
    journal = tmp_path / "conversations" / before["conversation_id"] / (eid + ".pending.json")
    real = cc._atomic_write_json
    def write(dest, payload):
        if dest == journal and (fault == "admission" or "receipt" in payload):
            raise OSError("synthetic private path")
        return real(dest, payload)
    replies.append({"draft": "DRAFT / NOT APPROVED FOR CUSTOMER DELIVERY\nVerified labor: USD 1680.00"})
    stable = snapshot(tmp_path)
    with monkeypatch.context() as m:
        m.setattr(cc, "_atomic_write_json", write)
        rejected = _request(client, execute, body, 400)
    assert rejected["saved"] is False and not rejected.get("receipt")
    assert "synthetic private path" not in json.dumps(rejected)
    if fault == "admission":
        assert not rejected["executed"] and not calls and snapshot(tmp_path) == stable
        assert not journal.exists()
        return
    assert rejected["executed"] and rejected["failure_recorded"] is False
    assert rejected["execution_id"] == eid and len(calls) == 1
    assert json.loads(journal.read_text())["phase"] == "ADMITTED"
    client = _reload(tmp_path)
    stable = snapshot(tmp_path)
    again = _request(client, execute, body, 400)
    assert not again["executed"] and not again["saved"] and not again.get("receipt")
    assert "unresolved pending" in again["error"]
    assert len(calls) == 1 and snapshot(tmp_path) == stable


def test_committed_synthesis_feedback_recovery_http(session, tmp_path, monkeypatch):
    from project_guardian import composition_outcome_feedback as feedback
    from test_conversation_store_containment import snapshot

    client, replies, calls = session
    path, execute, before = _prepare(client)
    eid = "exec_000000000000d0c1"
    body = {"expected_revision": before["checkpoint_revision"], "execution_id": eid, **SYNTH_AUTH}
    outcome = tmp_path / "data" / "composition_outcome_feedback" / "store.json"
    journal = tmp_path / "conversations" / before["conversation_id"] / (eid + ".pending.json")
    original = feedback._atomic_write_json
    def fault(dest, payload):
        if dest == outcome:
            raise OSError("synthetic feedback failure")
        return original(dest, payload)
    replies.append({"draft": "DRAFT / NOT APPROVED FOR CUSTOMER DELIVERY\nVerified labor: USD 1680.00"})
    with monkeypatch.context() as m:
        m.setattr(feedback, "_atomic_write_json", fault)
        first = _request(client, execute, body)
    assert first["verified"] and first["executed"] and first["outcome_feedback_status"] == "pending"
    assert journal.is_file() and len(calls) == 1 and _entries(client) == []
    client = _reload(tmp_path)
    stable = snapshot(tmp_path)
    denied = _request(client, execute, {**body, "authorize_compose_synthesize": False}, 403)
    assert not denied["saved"] and not denied["executed"] and snapshot(tmp_path) == stable
    recovered = _request(client, execute, body)
    assert recovered["verified"] and recovered["idempotent"] and recovered["saved"]
    assert not recovered["executed"] and not recovered["advanced"]
    assert recovered["outcome_feedback_status"] == "recorded"
    assert recovered["receipt"] == first["receipt"] and recovered["conversation"] == first["conversation"]
    assert recovered["checkpoint"] == first["checkpoint"] and not journal.exists()
    rows = _entries(client)
    assert len(rows) == 1 and rows[0]["receipt_id"] == eid and rows[0]["strategy_success"] is True
    stable = snapshot(tmp_path)
    again = _request(_reload(tmp_path), execute, body)
    assert again["outcome_feedback_status"] == "recorded" and not again["executed"]
    assert len(calls) == 1 and not replies and snapshot(tmp_path) == stable


@pytest.mark.parametrize("damage", ["completion", "foreign", "owner", "credit", "generation", "missing-proof"])
def test_original_before_write_feedback_proof_http(session, tmp_path, monkeypatch, damage):
    from project_guardian import composition_outcome_feedback as feedback
    from test_pending_execution_identity_fence import manifest
    from test_synthesis_recovery import _mutate_original_feedback_proof

    client, replies, calls = session
    _, execute, before = _prepare(client)
    eid = "exec_000000000000d0c1"
    body = {"expected_revision": before["checkpoint_revision"], "execution_id": eid, **SYNTH_AUTH}
    outcome = tmp_path / "data" / "composition_outcome_feedback" / "store.json"
    directory = tmp_path / "conversations" / before["conversation_id"]
    journal = directory / (eid + ".pending.json")
    original = feedback._atomic_write_json
    def fault(dest, payload):
        if dest == outcome:
            raise OSError("synthetic before write")
        return original(dest, payload)
    replies.append({"draft": "DRAFT / NOT APPROVED FOR CUSTOMER DELIVERY\nVerified labor: USD 1680.00"})
    with monkeypatch.context() as m:
        m.setattr(feedback, "_atomic_write_json", fault)
        first = _request(client, execute, body)
    assert first["verified"] and first["outcome_feedback_status"] == "pending"
    _mutate_original_feedback_proof(tmp_path, outcome, directory / "conversation.json",
                                    directory / "checkpoint.json", journal, damage)
    client = _reload(tmp_path)
    stable = manifest(tmp_path)
    replay = _request(client, execute, body)
    assert replay["outcome_feedback_status"] == "unavailable"
    assert replay["receipt"] == first["receipt"] and not replay["executed"] and not replay["advanced"]
    assert journal.exists() and manifest(tmp_path) == stable and len(calls) == 1
