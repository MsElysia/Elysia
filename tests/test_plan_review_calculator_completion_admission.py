"""Opt-in review admission for an actual writer-completed calculator step."""
import json
from unittest.mock import MagicMock

import pytest

from project_guardian import conversation_continuity as cc, local_memory_chat as chat
from test_control_panel_restricted_runtime import _auth, _memory, _panel
from test_conversation_store_containment import snapshot

GOAL = "Compare fictional flooring quotes"
CONSTRAINTS = ["Exclude freight."]
CONDITION = "Show sources."
ARGS = {"hourly_rate_usd": "35.50", "painters": 2, "days": 3, "hours_per_day": 8}
ABSENT = object()
FAULTS = [
    ("arguments", None), ("expected_result_type", None),
    ("verification_rule", None), ("last_failure_category", "verification_failed"),
    ("expected_result_type", "wrong"), ("verification_rule", "wrong"),
    ("arguments", ABSENT), ("expected_result_type", ABSENT),
    ("verification_rule", ABSENT), ("arguments", {}),
    ("arguments", {**ARGS, "extra": 1}),
    ("arguments", {**ARGS, "painters": True}),
    ("arguments", {**ARGS, "painters": 2.0}),
    ("arguments", {**ARGS, "days": "3"}),
    ("arguments", {**ARGS, "hours_per_day": 25}),
    ("arguments", {**ARGS, "hourly_rate_usd": " 35.50 "}),
    ("arguments", {**ARGS, "hourly_rate_usd": 35.5}),
    ("arguments", {**ARGS, "hourly_rate_usd": "free"}),
    ("execution_status", "none"), ("execution_status", "failed"),
    ("verification_status", "none"), ("verification_status", "failed"),
    ("execution_status", ABSENT), ("verification_status", ABSENT),
    ("last_failure_category", ""),
]


@pytest.fixture
def circuit(tmp_path, monkeypatch):
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", "fixture-planner:1")
    panel = _panel(_memory(tmp_path / "memory.json"), config={
        "contained_startup": True, "disposable_root": str(tmp_path)})
    client = panel.app.test_client()
    headers = _auth(panel)
    store = panel._conversation_store()
    cid = client.post("/api/conversations", headers=headers, json={
        "objective": GOAL, "constraints": CONSTRAINTS,
        "completion_condition": CONDITION}).get_json()["conversation_id"]
    store.create(objective="Unrelated synthetic conversation")
    wire, sent = [], []
    on_reply = []

    class Connection:
        def __init__(self, host, port, timeout):
            assert (host, port) == ("127.0.0.1", 11434)
            self.sock = self

        def connect(self): pass
        def settimeout(self, seconds): pass
        def close(self): pass

        def request(self, method, path, body=None, headers=None):
            self.path = path
            wire.append(path)
            payload = json.loads(body) if body else {}
            if path == "/api/tags":
                value = {"models": [{"name": "fixture-planner:1"},
                                    {"name": "fixture-checker:2"}]}
            elif path == "/api/show":
                value = {"model_info": {"general.architecture": "fixture"}}
            else:
                assert path == "/api/chat"
                sent.append(payload)
                answers = [
                    {"objective": GOAL, "steps": [{"capability": "local.documents.search",
                                                  "expected_outcome": "Find quotes"}]},
                    {"decision": "check", "step": 1, "reason": "missing_input"},
                    {"decision": "check", "operation": "find evidence", "check": "source_match"},
                ]
                value = {"model": payload["model"], "done": True, "done_reason": "stop",
                         "message": {"content": json.dumps(answers[len(sent) - 1])}}
            self.response = MagicMock()
            self.response.status = 200
            self.response.read.return_value = json.dumps(value).encode()

        def getresponse(self):
            if self.path == "/api/chat" and on_reply:
                on_reply[0](len(sent))
            return self.response

    monkeypatch.setattr(chat.http.client, "HTTPConnection", Connection)

    def post(suffix, data):
        response = client.post(f"/api/conversations/{cid}/{suffix}", headers=headers, json=data)
        assert response.status_code == 200, response.get_json()
        return response.get_json()

    def seed(kind):
        if kind in ("legacy", "committed_legacy"):
            if kind == "committed_legacy":
                store.write_checkpoint(cid, reason="operator")
            path = store._conv_path(cid)
            record = json.loads(path.read_bytes())
            record.pop("task_steps", None)
            path.write_text(json.dumps(record), encoding="utf-8")
            return
        state = post("task-state", {"expected_revision": 0,
                    "outstanding_steps": ["Calculate fixture labor", "Review materials"]})
        sid = state["conversation"]["task_steps"][0]["step_id"]
        if kind in ("unbound", "unbound_manual"):
            if kind == "unbound_manual":
                post(f"task-steps/{sid}/complete", {"expected_revision": 1})
            return
        capability = "local.documents.search" if kind == "document" else "calculator.labor"
        arguments = {"query": "fixture price"} if kind == "document" else ARGS
        post(f"task-steps/{sid}/bind", {"expected_revision": 1,
             "capability": capability, "arguments": arguments})
        if kind in ("pending", "pending_sparse"):
            return
        if kind == "manual":
            post(f"task-steps/{sid}/complete", {"expected_revision": 2})
            return
        grants = {"authorize_calculator": True, "execution_id": "exec_bbbbbbbbbbbbbbbb"}
        if kind == "document":
            directory = tmp_path / "docs"
            directory.mkdir()
            (directory / "quote.txt").write_text("fixture price: 35 dollars", encoding="utf-8")
            grants = {"authorize_documents_search": True, "documents_folder": str(directory)}
        result = post(f"task-steps/{sid}/execute", {"expected_revision": 2,
                       "authorize_record_completion": True, **grants})
        assert result["saved"] and result["executed"] and result["verified"], result
        step = store.get(cid)["task_steps"][0]
        assert step["status"] == "completed"
        assert step["completion_source"] == "operator_verified_execution"
        if kind != "document":
            assert step["arguments"] == ARGS
            assert step["expected_result_type"] == "usd_total"
            assert step["verification_rule"] == "deterministic_recompute"
        if kind == "historical":
            other = store.get(cid)["task_steps"][1]["step_id"]
            post(f"task-steps/{other}/complete", {"expected_revision": 3})
            store.write_checkpoint(cid, reason="operator", force=True)
            assert store.get(cid)["task_steps"][0]["completed_at_revision"] < store.get_checkpoint(cid)["revision"]

    def mutate(field, value):
        for path in (store._conv_path(cid), store._checkpoint_path(cid)):
            data = json.loads(path.read_bytes())
            step = data["task_steps"][0]
            if value is ABSENT:
                step.pop(field, None)
            else:
                step[field] = value
            if path == store._checkpoint_path(cid):
                data["content_sha256"] = cc._checkpoint_content_sha256(data)
            path.write_text(json.dumps(data), encoding="utf-8")
        record, checkpoint = store.get(cid), store.get_checkpoint(cid)
        assert checkpoint["content_sha256"] == cc._checkpoint_content_sha256(checkpoint)
        assert cc._canonical(cc._normalize_task_steps(record["task_steps"])) == cc._canonical(
            cc._normalize_task_steps(checkpoint["task_steps"]))

    def ask(mode):
        reopened = cc.ConversationStore(store.root)
        assert reopened.get(cid) == store.get(cid)
        assert reopened.get_checkpoint(cid) == store.get_checkpoint(cid)
        options = {"preview": {"preview_review_prompts": True},
                   "review": {"run_local_reviews": True, "checker_model": "fixture-checker:2"},
                   "ordinary": {}}[mode]
        return client.post("/api/composition/propose", headers=headers, json={
            "goal": GOAL, "constraints": CONSTRAINTS, "completion_condition": CONDITION,
            "conversation_id": cid, "expected_revision": store.get(cid)["checkpoint_revision"],
            **options})

    return seed, mutate, ask, wire, sent, on_reply, lambda: snapshot(tmp_path)


def stale(response, count):
    data = response.get_json()
    assert response.status_code == 409, data
    assert data["error"] == "plan_task_state_stale"
    assert data["review_status"] == "stale"
    assert data["planner_calls"] == min(1, count)
    assert data["review_calls"] == max(0, count - 1)
    assert data["authorization_granted"] is False
    assert not ({"validated", "proposed", "review_previews", "local_review"} & data.keys())


@pytest.mark.parametrize("mode", ["preview", "review"])
@pytest.mark.parametrize("field,value", FAULTS)
def test_accepted_pair_must_not_authorize_review(circuit, mode, field, value):
    seed, mutate, ask, wire, sent, _, footprint = circuit
    seed("verified")
    mutate(field, value)
    before = footprint()
    response = ask(mode)
    print(f"{mode} {field}: HTTP {response.status_code}; wire={wire}")
    assert footprint() == before
    stale(response, 0)
    assert not wire and not sent


@pytest.mark.parametrize("mode", ["preview", "review"])
@pytest.mark.parametrize("kind", ["verified", "historical", "manual", "pending", "pending_sparse", "unbound",
                                  "unbound_manual", "legacy", "committed_legacy", "document"])
def test_healthy_review_controls(circuit, mode, kind):
    seed, mutate, ask, wire, sent, _, footprint = circuit
    seed(kind)
    # Historical receipt detail is not a review admission requirement.
    if kind == "historical":
        for field in ("execution_receipt_id", "result_reference", "execution_history"):
            mutate(field, ABSENT)
    if kind == "pending_sparse":
        for field in ("arguments", "verification_rule", "expected_result_type"):
            mutate(field, None)
    before = footprint()
    response = ask(mode)
    data = response.get_json()
    assert response.status_code == 200, data
    assert data["authorization_granted"] is False
    assert data["planner_calls"] == 1
    assert data["review_calls"] == (2 if mode == "review" else 0)
    assert len(sent) == (3 if mode == "review" else 1)
    assert data["review_previews"]
    assert footprint() == before


@pytest.mark.parametrize("field,value", FAULTS[:4])
def test_ordinary_proposal_remains_single_planner(circuit, field, value):
    seed, mutate, ask, wire, sent, _, footprint = circuit
    seed("verified")
    mutate(field, value)
    before = footprint()
    response = ask("ordinary")
    assert response.status_code == 200, response.get_json()
    assert response.get_json()["authorization_granted"] is False
    assert len(sent) == 1
    assert "review_previews" not in response.get_json()
    assert footprint() == before


@pytest.mark.parametrize("count", [1, 2, 3])
def test_late_paired_corruption_stops_remaining_review(circuit, count):
    seed, mutate, ask, wire, sent, on_reply, footprint = circuit
    seed("verified")
    changed = []
    def change(n):
        if n == count:
            mutate("verification_rule", None)
            changed.append(footprint())
    on_reply.append(change)
    stale(ask("review"), count)
    assert len(sent) == count
    assert wire[-1] == "/api/chat"
    assert changed == [footprint()]
