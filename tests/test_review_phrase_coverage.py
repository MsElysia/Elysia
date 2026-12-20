"""Cross-check all matched approvals without sending extra data to workers."""
import pytest

from test_intelligence_coordinator import rig
from test_approved_phrase_variants import ALIAS, VALUE, payload

RED = "Vermilion red."
DIRECT = "Which boathouse door color?"


def save(rig, text, aliases):
    body = payload()
    body["statement"] = text
    body["approved_semantic_links_v1"][0]["aliases"] = aliases
    response = rig.client.post("/api/restricted/v1/facts", headers=rig.headers, json=body)
    assert response.status_code == 201, response.json
    return response.json["fact"]["fact_id"]


def withheld(rig, response, status=400):
    assert response.status_code == status, response.json
    assert response.json["reply"] is None and not response.json.get("answer_sources")
    assert VALUE not in response.text and RED not in response.text
    saved = rig.reopen()._conversation_store().get(response.json["conversation_id"])
    assert not any(m["role"] == "assistant" for m in saved["messages"])


def test_unmatched_common_alias_does_not_join_separate_requests(rig):
    save(rig, VALUE, ["boathouse door", "shared unused"])
    save(rig, RED, ["walkway gate", "shared unused"])
    rig.replies = [{"indices": [1]}] * 2
    response = rig.send("facts", "Which boathouse door and walkway gate?")
    assert response.status_code == 200, response.json
    assert len(response.json["answer_sources"]) == 1


@pytest.mark.parametrize("index", [1, 2])
def test_duplicate_text_keeps_coverage_without_borrowing_a_citation(rig, index):
    aliases = {save(rig, VALUE, [alias]): alias for alias in ("door color", "boathouse door")}
    kept, omitted = sorted(aliases)
    red = save(rig, RED, [aliases[omitted]])
    rig.replies = [{"indices": [index]}] * 2
    withheld(rig, rig.send("facts", DIRECT))
    rig.replies = [{"indices": [1, 2]}] * 2
    response = rig.send("facts", DIRECT)
    assert response.status_code == 200, response.json
    assert {r["source_id"] for r in response.json["answer_sources"]} == {kept, red}
    row, = [r for r in response.json["evidence_supplied"] if r["source_id"] == kept]
    assert [r["matched_alias"] for r in row["recall_reasons"]] == [aliases[kept]]
    assert omitted not in response.text
    for _, body in rig.calls:
        assert len(body["records"]) == 2
        assert all(set(r) == {"index", "text", "revision"} for r in body["records"])


@pytest.mark.parametrize("stage", ["first", "commit"])
def test_late_duplicate_can_change_coverage_without_changing_source_ids(rig, monkeypatch, stage):
    from types import SimpleNamespace
    from project_guardian import restricted_runtime_adapter as runtime

    # Force the duplicate to sort last. The original row and its own reason
    # stay unchanged, so only the new overlap can invalidate this review.
    save(rig, VALUE, ["boathouse door"])
    save(rig, RED, [ALIAS])
    inserted = []

    def add():
        with monkeypatch.context() as patch:
            patch.setattr(runtime, "uuid", SimpleNamespace(uuid4=lambda: SimpleNamespace(hex="f" * 32)))
            inserted.append(save(rig, VALUE, [ALIAS]))

    if stage == "first":
        rig.hook = lambda n: add() if n == 1 else None
    else:
        store = type(rig.panel._conversation_store())
        append = store.append_message

        def late(self, cid, **kwargs):
            if kwargs["role"] == "assistant":
                add()
            return append(self, cid, **kwargs)
        monkeypatch.setattr(store, "append_message", late)
    rig.replies = [{"indices": [1]}] * 2
    response = rig.send("facts", DIRECT)
    assert len(inserted) == 1
    withheld(rig, response, 503)
    assert len(rig.calls) == (1 if stage == "first" else 2)
