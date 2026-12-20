"""#234 C/D. Two in-memory serialization contracts, no provider binding."""
import json
import logging
from dataclasses import replace

import pytest

from project_guardian import local_memory_chat as chat
from tools import local_comparison as bench


class MessageFixture:
    """Fresh messages API shaped mock."""
    @staticmethod
    def encode(projected):
        return chat.canonical({"messages": projected}).encode()

    @staticmethod
    def decode(payload):
        system, user = json.loads(payload)["messages"]
        assert (system["role"], user["role"]) == ("system", "user")
        return system["content"], json.loads(user["content"])


class ContentFixture:
    """Independent instruction plus content blocks mock."""
    @staticmethod
    def encode(projected):
        system, user = projected
        return chat.canonical({"instructions": system["content"], "input": [
            {"type": "input_text", "text": user["content"]}]}).encode()

    @staticmethod
    def decode(payload):
        envelope = json.loads(payload)
        block, = envelope["input"]
        assert block["type"] == "input_text"
        return envelope["instructions"], json.loads(block["text"])


def attempt(renderer, destination, case, reopen, source, sink):
    rows, record = bench.evidence(reopen, case, source)
    role = "prepared" if renderer is MessageFixture else "check"
    messages = bench.prompt(case, record, role)
    decision = chat.ManualAuthorization("fixture", True, True, frozenset({"local.chat", "memory.read"}))
    projected = chat.project_context_for_destination(destination, decision, messages)
    wire = renderer.encode(projected)
    chat.verify_selected_fact_evidence(reopen(), rows)
    sink.append(wire)
    return renderer.decode(wire)


@pytest.mark.parametrize("long", [False, True])
def test_formats_agree_after_restart(tmp_path, long, monkeypatch, caplog):
    def offline(*args, **kwargs):
        raise AssertionError("no transport permitted")
    monkeypatch.setattr("socket.socket.connect", offline)
    caplog.set_level(logging.DEBUG)
    if long:
        case = replace(bench.cases(False)[1], request=(
            "Read the invoice for the crates. " + "Keep the report concise. " * 26
            + "Return the unit price in dollars. Exclude freight."), expected=7)
    else:
        case = replace(bench.cases(True)[3], request="Triangle area from base and height? Use m2.")
    reopen, source = bench.fixture(tmp_path, case)
    payloads = []
    left = attempt(MessageFixture, "local-ollama", case, reopen, source, payloads)
    right = attempt(ContentFixture, "local-ollama", case, reopen, source, payloads)
    assert left[0] != right[0] and left[1] == right[1]
    assert left[1] == {"request": case.request, "unit": case.unit,
                      "record": {"source_id": source, "text": case.statement, "revision": 2}}
    for payload in payloads:
        assert 0 < len(payload) < chat.PROMPT_BYTE_CAP
        assert b"private canary" not in payload and b"Superseded record" not in payload
    denied = []
    for renderer, destination in ((MessageFixture, "openai"), (ContentFixture, "openrouter"),
                                  (ContentFixture, "unknown"), (MessageFixture, "openai")):
        with pytest.raises(chat.ChatBoundaryError) as error:
            attempt(renderer, destination, case, reopen, source, denied)
        assert case.statement not in str(error.value) and source not in str(error.value)
    assert not denied and len(payloads) == 2
    assert case.statement not in caplog.text and source not in caplog.text
    print(f"long={long} local_calls=2 bytes={sum(map(len, payloads))} denied_attempts=4 denied_bytes=0")
