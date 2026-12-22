"""From corrected memory to a draft on the real contained panel. No live AI."""
import json
import re
import subprocess

import pytest

from test_intelligence_coordinator import rig
from test_control_panel_restricted_runtime import _auth, _memory, _panel
from project_guardian import cooperation
from project_guardian.document_ingestion import DocumentLibrary
from project_guardian.portable_facts import read_current_facts

CALC = "/api/composition/check-inclusion"
EXPORT = "/api/memory/export-current-facts"
CONFIRM = {"confirm": "download-current-facts"}
OLD = "Paloma fence | total=320 | item=10 | rate=20"
NEW = "Paloma fence | total=352 | item=10 | rate=20"
QUESTION = "What are the Paloma fence measurements?"
BASE = {"method": "exclude_once", "included": None, "packet": None}
VALUES = {"total": "320", "component": "10", "rate": "20"}


def reviewed(rig, cid=None, mode="guided"):
    rig.replies = [{"indices": [1]}] * 2
    result = rig.send(mode, QUESTION, **({"conversation_id": cid} if cid else {}))
    assert result.status_code == 200, result.json
    return result.json


def post(rig, **fields):
    return rig.client.post(CALC, json={**BASE, **fields}, headers=rig.headers)


def bound(response):
    return {"conversation_id": response["conversation_id"],
            "source": response["quantity_offer"]["source"]}


def test_local_to_peer_back_to_local_after_restart(rig):
    source = rig.save(OLD)
    answer = reviewed(rig)
    assert answer["quantity_offer"] == {"values": VALUES, "source": answer["answer_sources"][0]}
    cid = answer["conversation_id"]
    second = rig.send("guided", QUESTION, conversation_id=cid).json
    assert second["provider"] == "none" and bound(second) == bound(answer)
    before = rig.path.read_bytes()
    panel = rig.reopen()
    store = panel._conversation_store()
    messages = store.get(cid)["messages"]
    response = panel.app.test_client().post(CALC, headers=_auth(panel), json={**BASE, "reviewed": bound(second)})
    assert response.status_code == 200, response.json
    assert "no-store" in response.headers["Cache-Control"]
    check = response.json
    assert check["source"]["source_id"] == source
    assert check["input_kind"] == "built_in"
    assert check["question"] and check["amount_usd"] is None
    assert [s["amount_usd"] for s in check["scenarios"]] == ["6200.00", "6400.00"]
    shared = check["packet"] + check["review"]["frontier_prompt"]
    for private in ("Paloma", "320", "6200", source, cid, rig.headers["X-Elysia-Token"]):
        assert private not in shared
    checked = post(rig, reviewed=bound(second), packet=check["packet"], included=True).json
    assert checked["amount_usd"] == "6200.00" and checked["input_kind"] == "peer_format"
    advice = '{"included":"subtract", "separate":"keep", "unknown":"ask"}'
    proposed = post(rig, reviewed=bound(second), packet=advice, included=False).json
    assert proposed["amount_usd"] == "6400.00" and proposed["input_kind"] == "proposal"
    assert proposed["packet"] == check["packet"]
    assert rig.path.read_bytes() == before and store.get(cid)["messages"] == messages
    assert len(rig.calls) == 2


@pytest.mark.parametrize("change", ["correction", "new_fact", "new_doc", "turn", "constraint", "mixed", "revision"])
def test_changed_or_mixed_inputs_cannot_price_a_saved_offer(rig, change):
    source = rig.save(OLD)
    answer = reviewed(rig)
    link = bound(answer)
    cid = link["conversation_id"]
    store = rig.panel._conversation_store()
    if change == "correction":
        rig.save(NEW, source)
    elif change == "new_fact":
        rig.save("Paloma fence measurements are uncertain.")
    elif change == "new_doc":
        DocumentLibrary(rig.panel._runtime_memory_core()).import_bytes(
            "paloma.txt", b"New Paloma fence measurements need review.")
    elif change == "turn":
        store.append_message(cid, role="user", content="Another request")
    elif change == "constraint":
        store.update_task_fields(cid, {"constraints": ["Exclude the gates"]})
    elif change == "revision":
        link["source"]["revision"] = True
    denied = post(rig, reviewed=link, included=True, **(VALUES if change == "mixed" else {}))
    assert denied.status_code == (409 if change == "constraint" else 400), denied.json
    assert "amount_usd" not in denied.json and "Paloma" not in denied.text
    if change == "correction":
        current = reviewed(rig, cid)
        result = post(rig, reviewed=bound(current), included=True)
        assert result.json["amount_usd"] == "6840.00" and result.json["source"]["revision"] == 2
        assert len(rig.calls) == 4


def test_constrained_review_does_not_get_reused_after_clearing_constraints(rig):
    rig.save(OLD)
    store = rig.panel._conversation_store()
    cid = store.create(constraints=["Only quote."])["conversation_id"]
    constrained = reviewed(rig, cid)
    assert "quantity_offer" not in constrained
    store.update_task_fields(cid, {"constraints": []})
    fresh = reviewed(rig, cid)
    assert len(rig.calls) == 4 and fresh["quantity_offer"]
    assert fresh["kind"] == "source_agreement"


def test_reopen_near_history_limit_keeps_the_offer_usable(rig, monkeypatch):
    from project_guardian import intelligence_coordinator as coord, conversation_continuity as continuity
    monkeypatch.setattr(coord, "MAX_MESSAGES_RETAINED", 4)
    monkeypatch.setattr(continuity, "MAX_MESSAGES_RETAINED", 4)
    rig.save(OLD)
    first = reviewed(rig, mode="facts")
    cid = first["conversation_id"]
    assert reviewed(rig, cid)["kind"] == "source_rechecked"
    assert len(rig.calls) == 2
    fresh = reviewed(rig, cid)
    assert len(rig.calls) == 4 and fresh["kind"] == "source_agreement"
    assert post(rig, reviewed=bound(fresh), included=True).json["amount_usd"] == "6200.00"


def test_interleaved_turn_cannot_receive_another_requests_review(rig, monkeypatch):
    rig.save(OLD)
    store = type(rig.panel._conversation_store())
    append = store.append_message
    def interleave(self, cid, **kwargs):
        if kwargs["role"] == "assistant":
            append(self, cid, role="user", content="Which quantity?")
        return append(self, cid, **kwargs)
    monkeypatch.setattr(store, "append_message", interleave)
    rig.replies = [{"indices": [1]}] * 2
    result = rig.send("guided", QUESTION)
    assert result.status_code == 409 and result.json["reply"] is None
    assert "quantity_offer" not in result.json


def test_manual_path_needs_no_memory_and_ignores_no_invalid_advice(rig, monkeypatch):
    def forbidden():
        pytest.fail("manual check touched private memory")
    monkeypatch.setattr(rig.panel, "_restricted_adapter", forbidden)
    monkeypatch.setattr(rig.panel, "_conversation_store", forbidden)
    packet = cooperation.export_method("include_once")
    result = post(rig, **VALUES, packet=packet, method="include_once", included=False)
    assert result.status_code == 200 and result.json["amount_usd"] == "6600.00"
    for bad in (packet, " " + cooperation.export_method(), "", 0, {},
                '{"included":"subtract","separate":"keep","unknown":"keep"}',
                '{"included":"subtract","separate":"keep","unknown":"ask","tool":"run"}',
                '{"included":"add","included":"subtract","separate":"keep","unknown":"ask"}'):
        failure = post(rig, **VALUES, included=True, packet=bad)
        assert failure.status_code == 400 and "amount_usd" not in failure.json
    assert not rig.calls


@pytest.mark.parametrize("route", [CALC, EXPORT])
def test_explicit_admission_and_body_limits(rig, route):
    body = CONFIRM if route == EXPORT else {**BASE, **VALUES}
    for invalid in ({}, {**body, "send": True}, {**body, "conversation_id": "other"}):
        assert rig.client.post(route, headers=rig.headers, json=invalid).status_code == 400
    for raw in ("[]", "null", "{", " " * 4096 + json.dumps(body),
                '{"' + next(iter(body)) + '":false,' + json.dumps(body)[1:]):
        res = rig.client.post(route, headers=rig.headers, data=raw, content_type="application/json")
        assert res.status_code == 400
    assert rig.client.post(route + "?save=1", headers=rig.headers, json=body).status_code == 400
    assert rig.client.get(route, headers=rig.headers).status_code == 405


def test_download_only_after_confirmation(rig):
    source = rig.save(OLD)
    rig.save(NEW, source)
    before = rig.path.read_bytes()
    assert rig.client.post(EXPORT, headers=rig.headers, json={"confirm": True}).status_code == 400
    response = rig.client.post(EXPORT, headers=rig.headers, json=CONFIRM)
    assert response.status_code == 200
    assert response.headers["Content-Disposition"] == 'attachment; filename="elysia-current-facts.json"'
    assert "no-store" in response.headers["Cache-Control"]
    assert "Paloma" in response.text and OLD not in response.text
    assert read_current_facts(response.text)[0]["statement"] == NEW
    assert rig.path.read_bytes() == before
    rig.path.write_bytes(b"synthetic malformed fixture")
    error = rig.client.post(EXPORT, headers=rig.headers, json=CONFIRM)
    assert error.status_code == 503 and NEW not in error.text and "malformed fixture" not in error.text


def test_only_contained_panel_offers_controls(rig, tmp_path):
    panel = _panel(_memory(tmp_path / "old.json"))
    old = panel.app.test_client().get("/").text
    current = rig.client.get("/").text
    for key in ("inclusion-check", "export-current-facts"):
        assert f'id="{key}"' in current and f'id="{key}"' not in old
    script = re.search(r"<script>(.*?)</script>", current, re.S).group(1)
    subprocess.run(["node", "--check"], input=script, text=True, check=True, timeout=15)
