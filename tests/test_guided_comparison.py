"""Matched host-routing experiment. Scripted model proposals, never live quality.

Run pytest -qs on this file for generation counts and canonical prompt bytes.
Each arm gets its own disposable memory and the same five questions per case.
Inventory and model metadata requests do not count as generations.
"""
import hashlib

import pytest

from test_control_panel_restricted_runtime import _auth
from test_intelligence_coordinator import A, B, rig
from project_guardian import local_memory_chat as chat


@pytest.mark.parametrize("topic,old,new,first,second", [
    ("painting", "The depot siding is amber.", "The depot siding is teal.",
     "finish choice", "coating selection"),
    ("farming", "The barn bin stores rye.", "The barn bin stores oats.",
     "grain stock", "feed supply"),
    ("teaching", "The seminar meets Monday.", "The seminar meets Friday.",
     "class schedule", "lecture day"),
])
@pytest.mark.parametrize("mode", [None, "facts", "guided"], ids=["ordinary", "paired", "guided"])
def test_matched_five_turns(rig, monkeypatch, topic, old, new, first, second, mode):
    wire = chat.LocalOllama._request
    prompts = []

    def counted(model, method, route, payload=None):
        if (method, route) == ("POST", "/api/chat"):
            prompts.append(chat.canonical(payload["messages"]).encode())
        return wire(model, method, route, payload)

    monkeypatch.setattr(chat.LocalOllama, "_request", counted)
    cid = rig.panel._conversation_store().create()["conversation_id"]
    private = "Unrelated fictional orchid marker."
    for turn, phrase in enumerate([first, first, first, second, second]):
        panel = rig.reopen()
        client, headers = panel.app.test_client(), _auth(panel)
        if turn in (0, 2):
            statement, revision = (old, 1) if turn == 0 else (new, 2)
            route = "/api/restricted/v1/facts"
            save = client.post(route if turn == 0 else f"{route}/{source}/corrections",
                               headers=headers, json={
                "statement": statement, "approved_semantic_links_v1": [{
                    "concept": topic, "state": "selected_existing",
                    "aliases": [first] if turn == 0 else [first, second]}]})
            assert save.status_code == (201 if turn == 0 else 200)
            assert save.json["persistence_verified"] and save.json["fact"]["revision"] == revision
            if turn == 0:
                source = save.json["fact"]["fact_id"]
            else:
                assert save.json["fact"]["fact_id"] == source
        if turn == 1:
            assert client.post("/api/restricted/v1/facts", headers=headers,
                               json={"statement": private}).status_code == 201

        before = rig.path.read_bytes()
        begin = len(prompts)
        skip = mode == "guided" and turn in (1, 4)
        citation = {"source_id": source, "revision": revision, "chunk_id": source}
        body = {"message": f"What is the {phrase}?", "conversation_id": cid, "use_local_model": True}
        if mode:
            body["coordination"] = mode
            rig.replies = [] if skip else [{"indices": [1]}] * 2
        else:
            rig.replies = [{"answer": statement, "citations": [citation]}]
        result = client.post("/api/chat", headers=headers, json=body)
        assert result.status_code == 200, result.json
        assert result.json["reply"].endswith(statement)
        assert result.json["answer_sources"] == [
            dict(citation, source_sha256=hashlib.sha256(statement.encode()).hexdigest())]
        assert not result.json["tools_executed"] and not result.json["memory_written"]
        assert rig.path.read_bytes() == before
        assert not rig.replies
        expected = [] if skip else ([A, B] if mode else [A])
        assert [name for name, _ in rig.calls[begin:]] == expected
        assert len(prompts) - begin == len(expected)
        if mode:
            status = "source_rechecked" if skip else "source_agreement"
            assert result.json["coordination"]["status"] == status
        for prompt in prompts[begin:]:
            assert statement.encode() in prompt and private.encode() not in prompt
            if revision == 2:
                assert old.encode() not in prompt
    print(topic, mode or "ordinary", "scripted generations", len(prompts),
          "canonical prompt bytes", sum(map(len, prompts)))
