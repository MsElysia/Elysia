"""Offline restart proof for the contained coordinator. No installed models needed."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
MODELS = ("llama3.2:3b", "qwen3:4b")
OLD = "Depot siding finish is amber."
CURRENT = "Depot siding finish is silver."
LATEST = "Depot siding finish is cobalt."
QUESTION = "Which depot siding finish is current?"
RULES = ["Use the current selection.", "Exclude freight."]


def _phase(root, phase, state):
    from test_control_panel_restricted_runtime import _panel, _memory, _auth
    from project_guardian import local_memory_chat as chat

    path = root / "memory.json"
    panel = _panel(_memory(path), config={"contained_startup": True, "disposable_root": str(root)})
    store = panel._conversation_store()
    client = panel.app.test_client()
    headers = _auth(panel)

    def save(text, source=None):
        url = "/api/restricted/v1/facts" + (f"/{source}/corrections" if source else "")
        result = client.post(url, headers=headers, json={"statement": text})
        assert result.status_code == (200 if source else 201)
        assert result.json["persistence_verified"]
        return result.json["fact"]["fact_id"]

    if phase == "create":
        source = save(OLD)
        save("Unrelated private orchid marker.")
        cid = store.create(objective="Unrelated objective", constraints=RULES)["conversation_id"]
        store.append_message(cid, role="user", content="Unrelated prior turn.")
        return {"cid": cid, "source": source}

    cid, source = state["cid"], state["source"]
    messages = store.get(cid)["messages"]
    answers = [m for m in messages if m["role"] == "assistant"]
    if phase == "correct":
        assert save(CURRENT, source) == source
        return state
    if phase == "verify":
        assert [m["content"].split("• ")[-1] for m in answers] == [CURRENT, CURRENT, LATEST]
        assert [m["source_references"][0]["revision"] for m in answers] == ["2", "2", "3"]
        assert all(m["kind"] == "source_agreement" for m in answers)
        return state

    order = MODELS[::-1] if phase == "swap" else MODELS
    statement, revision = (LATEST, 3) if phase == "retry" else (CURRENT, 2)
    calls = []
    before = path.read_bytes()

    def wire(model, method, endpoint, payload=None):
        if (method, endpoint) == ("GET", "/api/tags"):
            return {"models": [{"name": name, "digest": hashlib.sha256(name.encode()).hexdigest()}
                               for name in MODELS]}
        if (method, endpoint) == ("POST", "/api/show"):
            return {"model_info": {"general.architecture": "fixture"}}
        assert (method, endpoint) == ("POST", "/api/chat")
        assert model.model == payload["model"] == order[len(calls)]
        envelope = payload["messages"]
        assert [m["role"] for m in envelope] == ["system", "user"]
        assert json.loads(envelope[1]["content"]) == {
            "request": QUESTION, "constraints": RULES,
            "records": [{"index": 1, "revision": revision, "text": statement}]}
        encoded = chat.canonical(envelope).encode()
        assert len(encoded) <= chat.PROMPT_BYTE_CAP
        assert all(x.encode() not in encoded for x in
                   [OLD, "Unrelated", str(root), cid, source, headers["X-Elysia-Token"]])
        calls.append({"sha": hashlib.sha256(encoded).hexdigest(), "bytes": len(encoded)})
        if phase == "interrupt" and len(calls) == 2:
            save(LATEST, source)
        return {"done": True, "model": model.model, "message": {"content": '{"indices":[1]}'}}

    with patch.dict(os.environ, ELYSIA_LOCAL_MODEL=order[0], ELYSIA_LOCAL_REVIEW_MODEL=order[1]), \
            patch.object(chat.LocalOllama, "_request", wire):
        result = client.post("/api/chat", headers=headers, json={
            "conversation_id": cid, "message": QUESTION, "use_local_model": True,
            "coordination": "facts"})
    assert len(calls) == 2
    if phase == "interrupt":
        assert result.status_code == 503 and result.json["reply"] is None
        assert [m for m in store.get(cid)["messages"] if m["role"] == "assistant"] == answers
        return state

    assert result.status_code == 200 and result.json["reply"].endswith(statement)
    assert path.read_bytes() == before
    ref, = result.json["answer_sources"]
    assert (ref["source_id"], ref["revision"]) == (source, revision)
    assert ref["source_sha256"] == hashlib.sha256(statement.encode()).hexdigest()
    receipt = result.json["coordination"]
    assert [row["model"] for row in receipt["calls"]] == list(order)
    assert [row["prompt_bytes"] for row in receipt["calls"]] == [c["bytes"] for c in calls]
    assert not receipt["factual_truth_verified"] and not result.json["tools_executed"]
    if phase == "swap":
        assert state["calls"] == calls  # identical full role envelopes, reversed workers
    if phase == "retry":
        assert all(a["sha"] != b["sha"] for a, b in zip(state["calls"], calls))
    return dict(state, calls=calls)


def test_restart_switch_and_interrupted_review(tmp_path):
    worker = (
        "import sys; sys.path[:0] = sys.argv[1:3]; "
        "from test_coordinator_process_restart import _child; _child(sys.argv[3])"
    )
    state = {}
    for phase in ("create", "correct", "first", "swap", "interrupt", "retry", "verify"):
        proc = subprocess.run([sys.executable, "-B", "-c", worker,
                               str(ROOT), str(ROOT / "tests"), phase],
                              input=json.dumps(state), text=True, capture_output=True,
                              cwd=tmp_path, timeout=60)
        assert proc.returncode == 0, (phase, proc.stderr[-1500:])
        state = json.loads(proc.stdout)


def _child(phase):
    import contextlib
    import io
    # Use only the parent's disposable working directory. No host dashboard or sockets.
    with patch("socket.socket.connect", side_effect=AssertionError("offline fixture")), \
            contextlib.redirect_stdout(io.StringIO()):
        output = _phase(Path.cwd(), phase, json.load(sys.stdin))
    print(json.dumps(output))
