"""Automatic file relay through real dashboard routes. Only Ollama HTTP is simulated."""
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Event

import pytest

from test_intelligence_coordinator import A, B
from test_plan_review_exchange_route import (
    PRIVATE, PROPOSE, RETURN, RULE, _FOCUS, _PRIVATE_FACT, _SHARE, _coordinated,
    _post_review, _saved_request, actual_wire, reply, rig,
)
from test_conversation_store_containment import snapshot

WINDOW = "/api/composition/browser-review"
ORDER, CHECK = "sequencing", "verification"


def _prepare(rig, *, peer=False, facts=False):
    body = _saved_request(rig)
    if facts:
        rig.replies.append(_FOCUS)
        source = dict(body, coordinate_review=dict(_SHARE, use_facts=True))
        prepared = _post_review(rig, PROPOSE, source)
        assert prepared.status_code == 200 and prepared.json["coordination"]["fact_count"] == 1
        pair = prepared.json["offline_review"]
        judge = dict(reply(body, pair), evaluate_with_local_ai=True, use_review_facts=True)
    else:
        pair, judge = _coordinated(rig, body)
    judge["browser_relay"] = True
    request = dict(conversation_id=body["conversation_id"], batch_id=pair["batch_id"],
                   use_peer=peer, run_local_review=True, phase="initial")
    if facts:
        request["use_review_facts"] = True
    return (dict(request, role=ORDER, file_text=pair[ORDER]),
            dict(request, role=CHECK, file_text=pair[CHECK]), judge)


def _ok(rig, route, body, answer):
    rig.replies.append(answer)
    result = _post_review(rig, route, body)
    assert result.status_code == 200, result.json
    assert result.cache_control.no_store and result.cache_control.private
    assert result.json["success"] and result.json["executed"] is result.json["authorization_granted"] is False
    assert not rig.replies and all(x not in result.text for x in (PRIVATE, RULE, "cobalt"))
    return result.json


def _initial(rig, request, judge):
    role = request["role"]
    expected = json.loads(judge[role])
    result = _ok(rig, WINDOW, request, expected["advice"])
    assert result["role"] == role and json.loads(result["reply"]) == expected
    assert result["model"] == (B if request["use_peer"] and role == CHECK else A)
    judge[role] = result["reply"]


def _pick(rig, order, check, judge, winner):
    _initial(rig, order, judge)
    _initial(rig, check, judge)
    decision = {"next": winner, "reason": "dependency" if winner == ORDER else "evidence"}
    result = _ok(rig, RETURN, judge, decision)
    assert result["coordination"]["next"] == result["follow_up"]["role"] == winner
    return dict(order, phase="follow_up", **result["follow_up"])


def _rejected(rig, request, route=WINDOW):
    count = len(rig.calls)
    result = _post_review(rig, route, request)
    assert result.status_code in (400, 403, 409, 422, 503), result.json
    assert not {"reply", "advice", "follow_up"} & result.json.keys()
    assert len(rig.calls) == count


@pytest.mark.parametrize("winner,peer", [(ORDER, False), (ORDER, True), (CHECK, True)])
def test_selector_and_judge_alone_receive_private_data(actual_wire, tmp_path, winner, peer):
    rig = actual_wire
    rig.save(_PRIVATE_FACT)
    order, check, judge = _prepare(rig, peer=peer, facts=True)
    before = snapshot(tmp_path)
    last = _pick(rig, order, check, judge, winner)
    result = _ok(rig, WINDOW, last, {"choice": 1})
    second = B if peer else A
    assert result["role"] == winner
    question = json.loads(last["file_text"])
    assert result["reply"] == question["questions"]["1"]
    assert [name for name, _ in rig.calls] == [A, A, second, A, A if winner == ORDER else second]
    prompts = [str(call["messages"]) for _, call in rig.calls]
    for i in (0, 3):
        assert PRIVATE in prompts[i] and _PRIVATE_FACT in prompts[i]
    first, other, unused = _SHARE["notes"]
    assert first in prompts[1] and other not in prompts[1]
    assert other in prompts[2] and first not in prompts[2]
    assert (first if winner == CHECK else other) not in prompts[4]
    tickets = [json.loads(judge[role])["request_id"] for role in (ORDER, CHECK)]
    for i in (1, 2, 4):
        assert all(x not in prompts[i] for x in (
            *tickets,
            PRIVATE, RULE, unused, "cobalt", order["conversation_id"], order["batch_id"],
            rig.headers["X-Elysia-Token"],
        ))
    _rejected(rig, last)
    _rejected(rig, judge, RETURN)
    _rejected(rig, order)
    assert snapshot(tmp_path) == before


def test_file_size_and_transport_size_are_distinct(actual_wire):
    rig = actual_wire
    body = _saved_request(rig)
    notes = [str(i) + '"' * 179 for i in range(4)]
    rig.replies.append(dict(_FOCUS, sequencing_notes=[1, 2, 3, 4]))
    prepared = _post_review(rig, PROPOSE, dict(body, coordinate_review=dict(_SHARE, notes=notes)))
    assert prepared.status_code == 200
    pair = prepared.json["offline_review"]
    order = dict(conversation_id=body["conversation_id"], batch_id=pair["batch_id"],
                 role=ORDER, phase="initial", run_local_review=True, use_peer=False,
                 file_text=pair[ORDER])
    assert len(pair[ORDER].encode()) <= 4096 < len(json.dumps(order, separators=(",", ":")).encode())
    _initial(rig, order, reply(body, pair))
    assert json.loads(rig.calls[-1][1]["messages"][-1]["content"])["context"]["notes"] == notes


def test_clarification_ends_both_turns(actual_wire):
    rig = actual_wire
    order, check, judge = _prepare(rig)
    for request in (order, check):
        judge[request["role"]] = request["file_text"].splitlines()[-1]
        _initial(rig, request, judge)
    result = _ok(rig, RETURN, judge, {"next": "clarify", "reason": "scope"})
    assert result["coordination"]["next"] == "clarify" and not result.get("follow_up")
    _rejected(rig, dict(order, phase="follow_up"))
    assert len(rig.calls) == 4


@pytest.mark.parametrize("case", ["no_opt_in", "truthy", "target", "file", "out_of_order",
                                  "manual", "peer_alias", "primary_changed", "stale_task"])
def test_denied_before_first_reviewer_generation(actual_wire, case):
    rig = actual_wire
    order, check, judge = _prepare(rig, peer=True)
    if case == "no_opt_in":
        order.pop("run_local_review")
    elif case == "truthy":
        order["use_peer"] = 1
    elif case == "target":
        order["destination"] = "another chat"
    elif case == "file":
        order["file_text"] = check["file_text"]
    elif case == "out_of_order":
        order = check
    elif case == "manual":
        _rejected(rig, judge, RETURN)
        return
    elif case == "peer_alias":
        rig.tags[1]["digest"] = rig.tags[0]["digest"]
    elif case == "primary_changed":
        rig.tags[0]["digest"] = "d" * 64
    elif case == "stale_task":
        store = rig.panel._conversation_store()
        store.append_message(order["conversation_id"], role="user", content="Update")
    _rejected(rig, order)


@pytest.mark.parametrize("case", ["repeat", "switch_mode", "peer_changed", "file", "replace_reply", "manual"])
def test_checked_round_bound_to_original_replies_and_models(actual_wire, case):
    rig = actual_wire
    order, check, judge = _prepare(rig, peer=True)
    _initial(rig, order, judge)
    if case == "repeat":
        _rejected(rig, order)
    elif case in ("replace_reply", "manual"):
        _initial(rig, check, judge)
        if case == "manual":
            judge.pop("browser_relay")
        else:
            judge[ORDER] = order["file_text"].splitlines()[-1]
        _rejected(rig, judge, RETURN)
    else:
        if case == "switch_mode":
            check["use_peer"] = False
        elif case == "peer_changed":
            rig.tags[1]["digest"] = "c" * 64
        else:
            check["file_text"] += " Extra task"
        _rejected(rig, check)


@pytest.mark.parametrize("case", ["wrong_role", "changed_file", "expired", "peer_changed", "facts_changed"])
def test_bound_follow_up_only(actual_wire, monkeypatch, case):
    from project_guardian import local_plan_review

    rig, clock = actual_wire, [0]
    monkeypatch.setattr(local_plan_review, "monotonic", lambda: clock[0])
    source = rig.save(_PRIVATE_FACT)
    requests = _prepare(rig, peer=True, facts=True)
    clock[0] = 600
    last = _pick(rig, *requests, CHECK)
    if case == "wrong_role":
        last["role"] = ORDER
    elif case == "changed_file":
        last["file_text"] += " "
    elif case == "expired":
        clock[0] = 901
    elif case == "facts_changed":
        rig.save("Cedar-River-36 seminar order requires special handling.", source)
    else:
        rig.tags[1]["digest"] = "c" * 64
    _rejected(rig, last)


@pytest.mark.parametrize("choice", [True, 0, 999, "1"])
def test_invalid_follow_up_spends_last_turn_without_advice(actual_wire, choice):
    rig = actual_wire
    last = _pick(rig, *_prepare(rig), ORDER)
    rig.replies.append({"choice": choice})
    result = _post_review(rig, WINDOW, last)
    assert result.status_code in (400, 409, 422, 503) and "reply" not in result.json
    assert len(rig.calls) == 5
    _rejected(rig, last)


def test_no_fresh_fact_consent_means_no_read(actual_wire, monkeypatch):
    rig = actual_wire
    rig.save(_PRIVATE_FACT)
    order, _, _ = _prepare(rig, facts=True)
    monkeypatch.setattr(rig.panel, "_restricted_adapter", lambda: pytest.fail("unsolicited fact access"))
    order.pop("use_review_facts")
    _rejected(rig, order)


def test_invalid_advice_cannot_trigger_another_generation(actual_wire):
    rig = actual_wire
    order, check, _ = _prepare(rig)
    rig.replies.append({"decision": "check", "step": 1, "reason": "missing_input"})
    result = _post_review(rig, WINDOW, order)
    assert result.status_code in (400, 409, 422, 503) and "reply" not in result.json
    assert len(rig.calls) == 2
    _rejected(rig, order)
    _rejected(rig, check)


def test_inflight_review_cannot_be_repeated_or_published_after_correction(actual_wire):
    rig, started, resume = actual_wire, Event(), Event()
    source = rig.save(_PRIVATE_FACT)
    order, _, judge = _prepare(rig, facts=True)
    rig.replies.append(json.loads(judge[ORDER])["advice"])

    def pause(route):
        if route == "/api/chat":
            started.set()
            assert resume.wait(15)

    rig.after_response = pause
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(_post_review, rig, WINDOW, order)
        try:
            assert started.wait(5)
            pool.submit(_rejected, rig, order).result(5)
            rig.save("Cedar-River-36 seminar order now includes freight.", source)
        finally:
            resume.set()
        result = first.result(5)
    assert result.status_code in (409, 503) and "reply" not in result.json
    assert len(rig.calls) == 2


@pytest.mark.parametrize("number", [2, 3])
def test_follow_up_can_choose_alternative_or_abstain(actual_wire, number):
    rig = actual_wire
    last = _pick(rig, *_prepare(rig), ORDER)
    result = _ok(rig, WINDOW, last, {"choice": number})
    assert result["reply"] == json.loads(last["file_text"])["questions"][str(number)]
    _rejected(rig, last)


@pytest.mark.parametrize("role,decision", [(ORDER, "check"), (ORDER, "defer"),
                                           (CHECK, "check"), (CHECK, "defer")])
def test_initial_window_prompt_uses_exact_role_examples(actual_wire, role, decision):
    rig = actual_wire
    order, check, judge = _prepare(rig, peer=True)
    if role == CHECK:
        _initial(rig, order, judge)
    request = order if role == ORDER else check
    expected = json.loads(judge[role])["advice"]
    target, code = ("step", "reason") if role == ORDER else ("operation", "check")
    example = {"decision": "check", target: expected[target],
               code: "missing_input" if role == ORDER else "source_match"}
    defer = {"decision": "defer", target: None, code: None}
    answer = expected if decision == "check" else defer
    count = len(rig.calls)
    result = _ok(rig, WINDOW, request, answer)
    assert len(rig.calls) == count + 1
    assert json.loads(result["reply"])["advice"] == answer
    model, payload = rig.calls[-1]
    assert model == (A if role == ORDER else B)
    assert payload["format"] == "json"
    assert payload["options"]["num_predict"] == 160
    system, user = payload["messages"]
    from project_guardian.local_memory_chat import canonical
    assert canonical(example) in system["content"]
    assert canonical(defer) in system["content"]
    assert "literal JSON null" in system["content"]
    assert "contract" not in json.loads(user["content"])
    assert all(secret not in str(payload) for secret in (
        PRIVATE, RULE, request["conversation_id"], request["batch_id"],
        json.loads(judge[role])["request_id"], rig.headers["X-Elysia-Token"],
    ))


@pytest.mark.parametrize("answer", [
    {"answer": 3, "reason": "null", "decision": "defer"},
    {"decision": "defer", "reason": "", "step": 2},
])
def test_native_malformed_sequencing_replies_still_retire_round(actual_wire, answer):
    rig = actual_wire
    order, check, judge = _prepare(rig)
    rig.replies.append(answer)
    result = _post_review(rig, WINDOW, order)
    assert result.status_code in (400, 409, 422, 503)
    assert not {"reply", "advice", "follow_up"} & result.json.keys()
    assert len(rig.calls) == 2 and not rig.replies
    _rejected(rig, order)
    _rejected(rig, check)
    _rejected(rig, judge, RETURN)


def _menu(payload):
    system = payload["messages"][0]["content"]
    return [json.loads(line) for line in system.split(
        "Allowed replies (copy one line):\n", 1)[1].splitlines()]


@pytest.mark.parametrize("role", [ORDER, CHECK])
def test_initial_window_menu_excludes_inadmissible_checks(actual_wire, role):
    rig = actual_wire
    order, check, judge = _prepare(rig, peer=True)
    if role == CHECK:
        _initial(rig, order, judge)
    request = order if role == ORDER else check
    _initial(rig, request, judge)
    menu = _menu(rig.calls[-1][1])
    if role == ORDER:
        assert menu == [
            {"decision": "check", "step": 2, "reason": "missing_input"},
            {"decision": "check", "step": 2, "reason": "prerequisites"},
            {"decision": "defer", "step": None, "reason": None},
        ]
    else:
        assert menu == [
            {"decision": "check", "operation": "extract values", "check": code}
            for code in ("source_match", "completeness", "duplicate_inputs")
        ] + [{"decision": "defer", "operation": None, "check": None}]


@pytest.mark.parametrize("deferred", [(), (ORDER,), (CHECK,), (ORDER, CHECK)])
def test_judge_prompt_lists_only_current_complete_decision_pairs(actual_wire, deferred):
    rig = actual_wire
    order, check, judge = _prepare(rig)
    for request in (order, check):
        if request["role"] in deferred:
            judge[request["role"]] = request["file_text"].splitlines()[-1]
        _initial(rig, request, judge)
    result = _ok(rig, RETURN, judge, {"next": "clarify", "reason": "scope"})
    expected = [{"next": "clarify", "reason": "scope"}]
    expected += [{"next": role, "reason": reason}
                 for role, reason in ((ORDER, "dependency"), (CHECK, "evidence"))
                 if role not in deferred]
    assert _menu(rig.calls[-1][1]) == expected
    assert result["coordination"]["next"] == "clarify" and not result.get("follow_up")
    assert len(rig.calls) == 4
    _rejected(rig, judge, RETURN)


def test_native_malformed_verification_still_retires_round(actual_wire, tmp_path):
    rig = actual_wire
    order, check, judge = _prepare(rig)
    before = snapshot(tmp_path)
    _initial(rig, order, judge)
    rig.replies.append({"decision": "extract records", "operation": "extract records",
                        "check": {"check": "source_match"}})
    response = _post_review(rig, WINDOW, check)
    assert response.status_code in (400, 409, 422, 503)
    assert not {"reply", "advice", "follow_up"} & response.json.keys()
    assert len(rig.calls) == 3
    _rejected(rig, check)
    _rejected(rig, judge, RETURN)
    assert snapshot(tmp_path) == before


def test_native_malformed_judge_still_returns_only_checked_advice(actual_wire, tmp_path):
    rig = actual_wire
    order, check, judge = _prepare(rig)
    before = snapshot(tmp_path)
    _initial(rig, order, judge)
    _initial(rig, check, judge)
    result = _ok(rig, RETURN, judge, {
        "next": "Step 3 (sum amounts) – Confirm every required input is available.",
        "reason": "missing_input",
    })
    assert result["coordination"]["status"] == "unavailable"
    assert result["coordination"]["next"] == "manual"
    assert set(result["advice"]) == {ORDER, CHECK}
    assert all(v["status"] == "check" for v in result["advice"].values())
    assert "follow_up" not in result and len(rig.calls) == 4
    _rejected(rig, judge, RETURN)
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("shape,step,operation,order_codes,check_codes", [
    ([{"step": 1, "operation": "find evidence", "requires": []}],
     1, "find evidence", ["missing_input"], ["source_match", "completeness", "duplicate_inputs"]),
    ([{"step": 1, "operation": "sum amounts", "requires": []},
      {"step": 2, "operation": "sum amounts", "requires": [1]}],
     2, "sum amounts", ["missing_input", "prerequisites", "duplicate_work"],
     ["source_match", "completeness", "duplicate_inputs", "recalculate"]),
    ([{"step": 1, "operation": "find evidence", "requires": []},
      {"step": 2, "operation": "find evidence", "requires": []}],
     2, "find evidence", ["missing_input"], ["source_match", "completeness", "duplicate_inputs"]),
])
def test_finite_menu_matches_existing_focus_and_shape_admission(
        shape, step, operation, order_codes, check_codes):
    from project_guardian.browser_review import BrowserRound
    from project_guardian.plan_review_coordination import Focus
    focus = Focus(A, "a" * 64, None, step, operation, (), ())
    relay = BrowserRound(focus, shape, {}, False)
    for role, target, code, value, codes in (
            (ORDER, "step", "reason", step, order_codes),
            (CHECK, "operation", "check", operation, check_codes)):
        assert relay.initial_replies(role) == [
            {"decision": "check", target: value, code: choice} for choice in codes
        ] + [{"decision": "defer", target: None, code: None}]
