"""Offline plan exchange on authenticated dashboard routes with a scripted planner."""
import json

import pytest

from test_intelligence_coordinator import rig
from project_guardian.local_memory_chat import LocalOllama

PROPOSE = "/api/composition/propose"
RETURN = "/api/composition/receive-reviews"
PRIVATE = "Review private seminar order Cedar-River-36."
RULE = "Exclude private freight 277."


@pytest.fixture(autouse=True)
def scripted_planner(rig, monkeypatch):
    def request(model, method, route, payload=None):
        if route == "/api/tags":
            return {"models": rig.tags}
        if route == "/api/show":
            return {"model_info": {"general.architecture": "fixture"}}
        assert (method, route) == ("POST", "/api/chat")
        rig.calls.append((model.model, payload))
        return {"done": True, "model": model.model,
                "message": {"content": json.dumps(rig.replies.pop(0))}}
    monkeypatch.setattr(LocalOllama, "_request", request)


def prepare(rig):
    cid = rig.panel._conversation_store().create(objective=PRIVATE, constraints=[RULE])["conversation_id"]
    return dict(conversation_id=cid, goal=PRIVATE, constraints=[RULE], completion_condition="",
                expected_revision=0, preview_review_prompts=True, prepare_offline_review=True)


def send(rig, body):
    rig.replies = [{"objective": PRIVATE, "steps": [
        {"capability": "local.documents.search", "expected_outcome": PRIVATE},
        {"capability": "compose.extract_fields", "expected_outcome": RULE, "depends_on": [0]}]}]
    result = rig.client.post(PROPOSE, json=body, headers=rig.headers)
    assert result.status_code == 200, result.json
    assert result.json["review_status"] == "offline" and result.json["review_calls"] == 0
    assert result.json["planner_calls"] == 1 and result.json["authorization_granted"] is False
    return result.json["offline_review"]


def reply(body, batch):
    answer = {"sequencing": dict(decision="check", step=2, reason="prerequisites"),
              "verification": dict(decision="check", operation="extract values", check="source_match")}
    data = {"conversation_id": body["conversation_id"], "batch_id": batch["batch_id"]}
    for role, proposal in answer.items():
        envelope = json.loads(batch[role].splitlines()[-1])
        envelope["advice"] = proposal
        data[role] = json.dumps(envelope)
    return data


def test_separate_role_questions_and_paired_return_without_grants(rig):
    body = prepare(rig)
    cid = body["conversation_id"]
    before = rig.panel._conversation_store().get(cid)
    pair = send(rig, body)
    assert set(pair) == {"sequencing", "verification", "batch_id"}
    for role in ["sequencing", "verification"]:
        assert all(x not in pair[role] for x in (PRIVATE, RULE, cid, pair["batch_id"],
                                                   rig.headers["X-Elysia-Token"]))
    assert '"requires"' in pair["sequencing"] and '"requires"' not in pair["verification"]
    request = reply(body, pair)
    assert rig.client.post(RETURN, json=request).status_code == 401
    for extra in [dict(verification=request["sequencing"]), dict(sequencing="Private raw reply"),
                  dict(execute=True), dict(batch_id=None)]:
        result = rig.client.post(RETURN, headers=rig.headers, json={**request, **extra})
        assert result.status_code == 400 and "advice" not in result.json
        assert "Private raw" not in result.text
    good = rig.client.post(RETURN, json=request, headers=rig.headers)
    assert good.status_code == 200, good.json
    assert good.json["success"] and not good.json["executed"] and not good.json["authorization_granted"]
    assert "Step 2" in good.json["advice"]["sequencing"]["advice"]
    assert "original sources" in good.json["advice"]["verification"]["advice"]
    assert PRIVATE not in good.text and "request_id" not in good.text
    assert rig.client.post(RETURN, json=request, headers=rig.headers).status_code == 409
    assert not rig.path.exists() and rig.panel._conversation_store().get(cid) == before
    assert len(rig.calls) == 1


@pytest.mark.parametrize("case", ["replaced", "restart", "revised", "new_message"])
def test_current_state_required_for_both_answers(rig, case):
    from test_control_panel_restricted_runtime import _auth
    body = prepare(rig)
    req = reply(body, send(rig, body))
    panel = rig.panel
    store = panel._conversation_store()
    if case == "replaced":
        send(rig, body)
    if case == "restart":
        panel = rig.reopen()
    if case == "revised":
        store.update_task_fields(body["conversation_id"], {"constraints": ["Changed"]})
    if case == "new_message":
        store.append_message(body["conversation_id"], role="user", content="Update")
    result = panel.app.test_client().post(RETURN, headers=_auth(panel), json=req)
    assert result.status_code == 409 and not result.json["success"]
    assert "advice" not in result.json
    assert len(rig.calls) == (2 if case == "replaced" else 1)


@pytest.mark.parametrize("extra", [dict(run_local_reviews=True), dict(preview_review_prompts=False),
                                   dict(prepare_offline_review=1), dict(conversation_id=None)])
def test_no_implicit_offline_round_and_no_mixed_model_disclosure(rig, extra):
    result = rig.client.post(PROPOSE, json={**prepare(rig), **extra}, headers=rig.headers)
    assert result.status_code == 400 and not rig.calls and "offline_review" not in result.json
