"""New message admission must precede every guard and durable side effect."""
import json
import math
import shutil
from contextlib import contextmanager

import pytest

from project_guardian.conversation_continuity import (
    ConversationStore, ContinuityError, MAX_MESSAGES_RETAINED,
)
from test_conversation_store_containment import snapshot
from test_intelligence_coordinator import rig
from test_control_panel_restricted_runtime import ORIGINAL, CORRECTED


class Hostile:
    def _unexpected(self, *args, **kwargs):
        raise AssertionError("invalid input invoked hostile protocol")
    __repr__ = __str__ = __hash__ = __bool__ = __eq__ = strip = _unexpected


class HostileString(str):
    __repr__ = __str__ = __hash__ = __bool__ = __eq__ = strip = Hostile._unexpected


INVALID_TYPES = [
    ("list", []), ("tuple", ("chat",)), ("none", None), ("bool", False),
    ("integer", 4), ("float", 1.0), ("infinity", float("inf")), ("nan", float("nan")),
    ("dict", {"type": "chat"}), ("bytes", b"chat"), ("object", Hostile()),
    ("str-subclass", HostileString("chat")),
]
CASES = ([(field, name, value) for field in ("role", "content", "kind")
          for name, value in INVALID_TYPES]
         + [("role", "unknown", "tool"), ("role", "case", "USER"),
            ("role", "padded", " user "), ("role", "empty", ""), ("role", "blank", " "),
            ("content", "empty", ""), ("content", "blank", " \t\n"), ("content", "long", "x"*8001),
            ("kind", "empty", ""), ("kind", "blank", " \t\n")])


@pytest.fixture(scope="module", params=[0, MAX_MESSAGES_RETAINED, MAX_MESSAGES_RETAINED + 1],
                ids=["below-limit", "at-limit", "existing-archive"])
def seeded(tmp_path_factory, request):
    root = tmp_path_factory.mktemp("message-admission-seed")
    store = ConversationStore(root, outcome_store=object())
    a = store.create(objective="Fictional A")["conversation_id"]
    b = store.create(objective="Fictional B")["conversation_id"]
    for i in range(request.param):
        store.append_message(a, role="user", content=f"Fictional message {i}")
    store.append_message(b, role="system", content="Unrelated history")
    return root, a, b


@pytest.fixture
def cloned(seeded, tmp_path):
    seed, a, b = seeded
    root = tmp_path / "clone"
    shutil.copytree(seed, root)
    return root, ConversationStore(root, outcome_store=object()), a, b


@pytest.mark.parametrize("field,name,value", CASES, ids=[f"{f}-{n}" for f,n,_ in CASES])
def test_invalid_new_fields_refused_twice(cloned, field, name, value):
    root, store, a, b = cloned
    before = snapshot(root)
    guards = []
    @contextmanager
    def guard():
        guards.append("entered")
        yield
    kwargs = {"role": "assistant", "content": "Synthetic invalid input", "kind": "chat"}
    kwargs[field] = value
    try:
        for _ in range(2):
            with pytest.raises(ContinuityError, match=f"^invalid message {field}$"):
                store.append_message(a, **kwargs, commit_guard=guard)
            assert snapshot(root) == before
            assert not guards
    finally:
        assert snapshot(root) == before
        assert not guards
    reopened = ConversationStore(root, outcome_store=object())
    assert reopened.get(b) == store.get(b)


@pytest.mark.parametrize("kind", ["chat", "source_agreement", "draft_reviewed", "  custom legacy class  ", "x"*9000])
def test_exact_valid_strings_and_provenance(tmp_path, kind):
    store = ConversationStore(tmp_path, outcome_store=object())
    a = store.create(objective="Fictional A")["conversation_id"]
    refs = [{"source_id": "fact_fixture", "revision": 3, "chunk_id": "chunk_fixture",
             "filename":"fixture.txt", "page": 1, "source_sha256": "a"*64, "authorization": "not stored"}]
    for role in ("system", "user", "assistant"):
        store.append_message(a, role=role, content=" \t" + "x"*8000 + " \n", kind=kind,
                             source_references=refs)
    saved = ConversationStore(tmp_path, outcome_store=object()).get(a)["messages"]
    assert [m["role"] for m in saved] == ["system", "user", "assistant"]
    for msg in saved:
        assert msg["content"] == "x"*8000 and msg["kind"] == kind
        assert msg["source_references"] == [{"source_id": "fact_fixture", "revision": "3",
            "chunk_id": "chunk_fixture", "filename": "fixture.txt", "page": "1", "source_sha256": "a"*64}]


def test_retention_retry_and_legacy_opaque_data(tmp_path):
    store = ConversationStore(tmp_path, outcome_store=object())
    a = store.create(objective="Fictional A")["conversation_id"]
    b = store.create(objective="Fictional B")["conversation_id"]
    for i in range(MAX_MESSAGES_RETAINED):
        store.append_message(a, role="user", content=f"Note {i}")
    current = store.get(a)
    current["messages"][0]["kind"] = "legacy unknown classification"
    current["messages"][1]["kind"] = {"historical": "opaque"}  # Do not migrate old stored rows.
    store._conv_path(a).write_text(json.dumps(current), encoding="utf-8")
    index = json.loads(store._index_path().read_text())
    index["opaque"] = {"historical": float("inf")}
    row = next(r for r in index["conversations"] if r["conversation_id"] == b)
    row["extra"] = {"value": float("inf")}
    store._index_path().write_text(json.dumps(index), encoding="utf-8")
    before = snapshot(tmp_path)
    for bad in (float("inf"), ("chat",)):  # The two historical archive regressions.
        for _ in range(2):
            with pytest.raises(ContinuityError, match="^invalid message kind$"):
                store.append_message(a, role="assistant", content="Invalid", kind=bad)
            assert snapshot(tmp_path) == before
    for n in range(2):
        store = ConversationStore(tmp_path, outcome_store=object())
        store.append_message(a, role="assistant", content=f"Valid retry {n}", kind="new class")
    store = ConversationStore(tmp_path, outcome_store=object())
    archive = store._conv_dir(a) / "messages_archive.jsonl"
    assert [json.loads(x) for x in archive.read_text().splitlines()] == current["messages"][:2]
    saved = store.get(a)["messages"]
    assert saved[:198] == current["messages"][2:] and len(saved) == MAX_MESSAGES_RETAINED
    assert [m["content"] for m in saved[-2:]] == ["Valid retry 0", "Valid retry 1"]
    assert all(m["kind"] == "new class" for m in saved[-2:])
    index = json.loads(store._index_path().read_text())
    assert math.isinf(index["opaque"]["historical"])
    assert math.isinf(next(r for r in index["conversations"] if r["conversation_id"] == b)["extra"]["value"])
    assert store.get(b)["objective"] == "Fictional B"


def test_authenticated_ordinary_fact_review_and_draft_kinds(rig):
    source = rig.save(ORIGINAL)
    rig.save(CORRECTED, source)
    store = rig.panel._conversation_store()
    a = store.create(objective="Synthetic objective")["conversation_id"]
    rig.replies = [{"indices": [1]}, {"indices": [1]}]
    res = rig.send("facts", conversation_id=a)
    assert res.status_code == 200, res.json
    saved = rig.reopen()._conversation_store().get(a)["messages"]
    assert saved[-1]["kind"] == "source_agreement"
    refs = [{key: str(row[key])[:240] for key in ("source_id", "revision", "chunk_id", "filename", "page", "source_sha256") if key in row}
            for row in res.json["answer_sources"]]
    assert refs and refs[0]["source_id"] == source and refs[0]["revision"] == "2"
    assert saved[-1]["source_references"] == refs
    rig.replies = [{"answer": "Ordinary reply."}]
    res = rig.send(None, "Hello.", conversation_id=a)
    assert res.status_code == 200, res.json
    rig.replies = [{"checks": ["Keep fictional."]}, {"draft": "Fictional draft."}, {"accept": True}]
    res = rig.send("draft", "Draft a note. Keep fictional.", conversation_id=a)
    assert res.status_code == 200, res.json
    saved = rig.reopen()._conversation_store().get(a)["messages"]
    assert [m["kind"] for m in saved] == ["chat", "source_agreement", "chat", "chat", "chat", "draft_reviewed"]
    assert saved[1]["source_references"] == refs
