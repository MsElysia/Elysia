"""Exact selected TXT chunk inspection through authenticated, contained routes."""
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest
from werkzeug.datastructures import MultiDict

from test_document_ai_suggestion import panel_at, transport, MODEL
from test_control_panel_restricted_runtime import _auth
from test_conversation_store_containment import snapshot
from project_guardian.document_ingestion import DOCUMENT_ASSOCIATION_FIELD

URL = "/api/documents/preview-chunk"
NAME = "synthetic.txt"
RAW = ("\ufeff  First line 😀\r\n" + " " * 2600 + "middle café\r\n" * 260 +
       "final distinct words\r\n  ").encode("utf-8")
VERSION = "document-v1"


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def expected_chunks(raw):
    # Independent oracle: normalized code-point offsets, overlapping windows,
    # compact numbering when a window contains only whitespace.
    text = raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n").strip()
    return [(i, text[i:i + 1200]) for i in range(0, len(text), 1000)
            if text[i:i + 1200].strip()]


def preview(host, raw=RAW, name=NAME):
    response = host.app.test_client().post("/api/documents/preview", headers=_auth(host),
                                          data={"file": (io.BytesIO(raw), name)})
    assert response.status_code == 200, response.get_json()
    return response.get_json()["preview"]


def fields(raw=RAW, name=NAME, index=0, **overrides):
    digest = sha(raw)
    values = {"preview_sha256": digest, "processing_version": VERSION,
              "chunk_number": str(index), "chunk_id": f"doc_{digest}:{VERSION}:{index}",
              "preview_chunk_count": str(len(expected_chunks(raw)))}
    values.update(overrides)
    return MultiDict([("file", (io.BytesIO(raw), name)), *values.items()])


def post(host, data=None):
    return host.app.test_client().post(URL, headers=_auth(host),
                                       data=fields() if data is None else data)


def test_exact_selected_chunks_and_save_unchanged(tmp_path, monkeypatch):
    from project_guardian.local_memory_chat import LocalOllama
    monkeypatch.setattr(LocalOllama, "_request",
                        lambda *a, **kw: pytest.fail("No model call authorized"))
    host = panel_at(tmp_path)
    p = preview(host)
    rows = expected_chunks(RAW)
    assert len(rows) > 2 and p["chunk_count"] == len(rows)
    assert p["chunk_preview_available"] is True and p["association_available"] is False
    before = snapshot(tmp_path)
    assert p["preview_text"] == "".join(t for _, t in rows)[:4000]
    assert rows[1][0] > 1000  # Compact ordinal 1 is not window offset 1000.
    assert p["chunk_preview_manifest"] == [
        {"start": start, "end": start + len(text), "content_sha256": sha(text.encode())}
        for start, text in rows
    ]
    results = []
    for index in (0, 1, len(rows) - 1):
        response = post(host, fields(index=index))
        assert response.status_code == 200, response.get_json()
        body = response.get_json()
        assert set(body) == {"success", "chunk"} and body["success"] is True
        start, text = rows[index]
        expected = {"source_id": p["source_id"], "preview_sha256": sha(RAW),
                    "processing_version": VERSION, "chunk_number": index,
                    "chunk_id": f"{p['source_id']}:{VERSION}:{index}",
                    "content_sha256": sha(text.encode()), "chunk_count": len(rows),
                    "page": 1, "start": start, "end": start + len(text), "text": text}
        assert body["chunk"] == expected
        assert len(text) <= 1200
        results.append(expected)
        assert snapshot(tmp_path) == before
    # Multi-chunk association and AI meaning remain fenced.
    client = host.app.test_client()
    approval = {"preview_sha256": sha(RAW), "links": [{"concept": "topic",
                 "aliases": ["topic phrase"], "state": "selected_existing"}]}
    denied = client.post("/api/documents", headers=_auth(host), data={
        "file": (io.BytesIO(RAW), NAME), "preview_sha256": sha(RAW),
        DOCUMENT_ASSOCIATION_FIELD: json.dumps(approval)})
    assert denied.status_code == 400 and snapshot(tmp_path) == before
    denied = client.post("/api/documents/suggest-association", headers=_auth(host), data={
        "file": (io.BytesIO(RAW), NAME), "preview_sha256": sha(RAW),
        "authorize_local_suggestion": "true"})
    assert denied.status_code == 400 and snapshot(tmp_path) == before
    saved = client.post("/api/documents", headers=_auth(host),
                        data={"file": (io.BytesIO(RAW), NAME), "preview_sha256": sha(RAW)})
    assert saved.status_code == 200, saved.get_json()
    receipt = saved.get_json()["document"]
    assert receipt["chunk_count"] == len(rows) and DOCUMENT_ASSOCIATION_FIELD not in receipt
    assert "chunk_preview_manifest" not in receipt
    chunks = {e["metadata"]["chunk_id"]: e for e in host._runtime_memory_core().memory_log
              if e.get("category") == "document_chunk"}
    for result in results:
        row = chunks[result["chunk_id"]]
        assert row["thought"] == result["text"]
        assert row["metadata"]["content_sha256"] == result["content_sha256"]
    assert preview(host)["chunk_preview_available"] is False
    assert "chunk_preview_manifest" not in preview(host)
    after = snapshot(tmp_path)
    assert post(host).status_code == 400
    assert post(panel_at(tmp_path)).status_code == 400
    assert snapshot(tmp_path) == after


def test_exact_chunk_rejects_invalid_requests_without_writes(tmp_path):
    host = panel_at(tmp_path)
    assert preview(host)["chunk_preview_available"] is True
    before = snapshot(tmp_path)
    client = host.app.test_client()
    assert client.post(URL, data=fields()).status_code == 401
    bad_headers = dict(_auth(host), **{"X-Elysia-Token": "bad-synthetic-token"})
    assert client.post(URL, headers=bad_headers, data=fields()).status_code in (401, 403)
    assert client.post(URL, headers=_auth(host), data=fields(),
                       environ_overrides={"REMOTE_ADDR": "192.0.2.2"}).status_code == 403
    for key, value in [
        ("preview_sha256", "0" * 64), ("processing_version", "document-v2"),
        ("chunk_id", "wrong"), ("preview_chunk_count", "2"),
        ("chunk_number", "-1"), ("chunk_number", "01"), ("chunk_number", "1.0"),
        ("chunk_number", "20000"), ("chunk_number", "1\n"),
        ("chunk_number", str(len(expected_chunks(RAW)))),
        ("preview_chunk_count", "20001"),
        ("approved_document_association_v1", "{}"), ("authorize_local_suggestion", "true"),
    ]:
        r = post(host, fields(**{key: value}))
        assert r.status_code == 400 and "chunk" not in r.get_json(), (key, value, r.status_code)
    for key in ("preview_sha256", "processing_version", "chunk_number", "chunk_id", "preview_chunk_count"):
        data = fields(); del data[key]
        assert post(host, data).status_code == 400
        data = fields(); data.add(key, data[key])
        assert post(host, data).status_code == 400
    data = fields(); data.add("file", (io.BytesIO(RAW), NAME))
    assert post(host, data).status_code == 400
    data = fields(); data.setlist("file", [(io.BytesIO(RAW + b"changed"), NAME)])
    assert post(host, data).status_code == 400
    for raw, name in [(b"short", NAME), (RAW, "synthetic.md"), (RAW, "../unsafe.txt")]:
        assert post(host, fields(raw=raw, name=name)).status_code == 400
    invalid = b"\xff" * 2000
    malformed = fields(preview_sha256=sha(invalid),
                       chunk_id=f"doc_{sha(invalid)}:{VERSION}:0", preview_chunk_count="2")
    malformed.setlist("file", [(io.BytesIO(invalid), NAME)])
    assert post(host, malformed).status_code == 400
    for ineligible in (preview(host, b"short"), preview(host, RAW, "synthetic.md")):
        assert ineligible["chunk_preview_available"] is False
        assert "chunk_preview_manifest" not in ineligible
    assert snapshot(tmp_path) == before


def test_exact_chunk_refuses_orphan_and_race(tmp_path, monkeypatch):
    from project_guardian import document_ingestion as ingestion

    host = panel_at(tmp_path)
    library = ingestion.DocumentLibrary(host._runtime_memory_core())
    p = preview(host)
    other_managed = library.root / (p["source_id"] + ".md")
    other_managed.write_bytes(b"synthetic orphan, not a receipt")
    before = snapshot(tmp_path)
    assert preview(host)["chunk_preview_available"] is False
    assert post(host).status_code == 400
    assert snapshot(tmp_path) == before
    other_managed.unlink()

    original = ingestion._extract_bytes
    def racing_extract(raw, path, extension, source):
        result = original(raw, path, extension, source)
        if path is None:
            # A competing ordinary import completes while this request is
            # deriving its proof. The preview must not publish stale eligibility.
            library.import_bytes(NAME, RAW)
        return result

    monkeypatch.setattr(ingestion, "_extract_bytes", racing_extract)
    response = post(host)
    assert response.status_code == 400 and "chunk" not in response.get_json()
    receipt, = library.receipts()
    assert receipt["status"] == "completed" and DOCUMENT_ASSOCIATION_FIELD not in receipt


def test_exact_chunk_rendered_queue(tmp_path, transport):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js required for rendered queue")
    root = tmp_path / "runtime"
    root.mkdir()
    host = panel_at(root)
    p = preview(host)
    index = 1
    first = post(host, fields(index=0))
    assert first.status_code == 200
    last = post(host, fields(index=len(expected_chunks(RAW)) - 1))
    assert last.status_code == 200
    response = post(host, fields(index=index))
    assert response.status_code == 200, response.get_json()
    transport["answer"] = json.dumps(ADVICE)
    advisory = advise(host)
    assert advisory.status_code == 200, advisory.get_json()
    html = host.app.test_client().get("/").get_data(as_text=True)
    start = html.index("        window._documentPreviewQueue = [];")
    marker = "        window.searchImportedDocuments = function()"
    end = html.index(marker, start)
    handler = tmp_path / "rendered_queue.js"
    handler.write_text(html[start:end] + marker, encoding="utf-8")
    script = Path(__file__).with_name("test_document_exact_chunk_preview_ui.js")
    before = snapshot(root)
    result = subprocess.run([node, str(script), "--route"], cwd=script.parent.parent,
        input=json.dumps({"preview": p, "result": response.get_json(), "index": index, "first": first.get_json(),
                          "genuine": [first.get_json(), response.get_json(), last.get_json()],
                          "advice": advisory.get_json()}),
        env=dict(os.environ, ELYSIA_TEST_RENDERED_DASHBOARD=str(handler)),
        text=True, capture_output=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert "PASS exact chunk preview" in result.stdout
    assert snapshot(root) == before


ADVICE_URL = "/api/documents/suggest-chunk-association"
ADVICE = {"concept": "middle_text", "aliases": ["middle record"], "evidence": "middle café"}


def advice_fields(index=1, raw=RAW, name=NAME, **overrides):
    start, text = expected_chunks(raw)[index]
    data = fields(raw=raw, name=name, index=index)
    data.update({"chunk_start": str(start), "chunk_end": str(start + len(text)),
                 "content_sha256": sha(text.encode()), "authorize_local_suggestion": "true"})
    for key, value in overrides.items():
        data.setlist(key, [value])
    return data


def advise(host, data=None):
    return host.app.test_client().post(ADVICE_URL, headers=_auth(host),
                                       data=advice_fields() if data is None else data)


def test_exact_chunk_advice_is_local_selected_read_only(tmp_path, transport):
    host = panel_at(tmp_path)
    before = snapshot(tmp_path)
    p = preview(host)
    selected = post(host, fields(index=1)).get_json()["chunk"]
    assert transport["requests"] == []
    assert selected["start"] > 1000
    transport["answer"] = json.dumps(ADVICE)
    response = advise(host)
    assert response.status_code == 200, response.get_json()
    result = response.get_json()
    assert set(result) == {"success", "chunk", "model", "prompt_version", "suggestion"}
    assert result["chunk"] == {k: v for k, v in selected.items() if k != "text"}
    assert result["suggestion"] == ADVICE and result["model"] == MODEL
    assert result["prompt_version"] == "document-concept-v1"
    assert transport["requests"] == [(MODEL, 11434, path) for path in
                                     ("/api/tags", "/api/show", "/api/chat")]
    payload, = transport["payloads"]
    assert json.loads(payload["messages"][-1]["content"]) == {"passage": selected["text"]}
    assert NAME not in json.dumps(payload) and p["sha256"] not in json.dumps(payload)
    assert snapshot(tmp_path) == before
    saved = host.app.test_client().post("/api/documents", headers=_auth(host),
        data={"file": (io.BytesIO(RAW), NAME), "preview_sha256": sha(RAW)})
    assert saved.status_code == 200
    assert DOCUMENT_ASSOCIATION_FIELD not in saved.get_json()["document"]
    assert advise(host).status_code == 400
    assert len(transport["payloads"]) == 1


def test_exact_chunk_advice_rejects_before_model(tmp_path, transport):
    host = panel_at(tmp_path)
    preview(host)
    before = snapshot(tmp_path)
    client = host.app.test_client()
    assert client.post(ADVICE_URL, data=advice_fields()).status_code == 401
    assert client.post(ADVICE_URL, headers=_auth(host), data=advice_fields(),
                       environ_overrides={"REMOTE_ADDR": "192.0.2.2"}).status_code == 403
    for key, value in [("authorize_local_suggestion", "false"),
        ("chunk_start", "0"), ("chunk_end", "1200"), ("content_sha256", "0"*64),
        ("preview_sha256", "0"*64), ("processing_version", "document-v2"),
        ("chunk_number", "0"), ("chunk_number", "01"), ("chunk_id", "wrong"),
        ("preview_chunk_count", "2"), ("model", "other"), ("text", "other")]:
        assert advise(host, advice_fields(**{key: value})).status_code in (400, 403)
    for key in ("authorize_local_suggestion", "chunk_start", "chunk_end", "content_sha256",
                "preview_sha256", "processing_version", "chunk_number", "chunk_id", "preview_chunk_count"):
        data = advice_fields(); del data[key]
        assert advise(host, data).status_code in (400, 403)
        data = advice_fields(); data.add(key, data[key])
        assert advise(host, data).status_code in (400, 403)
    assert advise(host, advice_fields(name="synthetic.md")).status_code == 400
    data = advice_fields(); data.setlist("file", [(io.BytesIO(RAW+b"!"), NAME)])
    assert advise(host, data).status_code == 400
    assert transport["requests"] == [] and snapshot(tmp_path) == before


@pytest.mark.parametrize("reply", ["{}", "private failure", json.dumps(dict(ADVICE, evidence="First line")),
                                  json.dumps(dict(ADVICE, state="selected_existing")),
                                  json.dumps(dict(ADVICE, aliases=["duplicate", "Duplicate"]))])
def test_exact_chunk_advice_rejects_bad_reply(tmp_path, transport, reply):
    host = panel_at(tmp_path)
    preview(host)
    before = snapshot(tmp_path)
    transport["answer"] = reply
    response = advise(host)
    assert response.status_code == 422 and "suggestion" not in response.get_json()
    assert b"private failure" not in response.data
    assert snapshot(tmp_path) == before


def test_exact_chunk_advice_drops_result_if_source_changes(tmp_path, transport, monkeypatch):
    from project_guardian.document_ingestion import DocumentLibrary
    from project_guardian.local_memory_chat import LocalOllama

    host = panel_at(tmp_path)
    p = preview(host)
    transport["answer"] = json.dumps(ADVICE)
    model_request = LocalOllama._request
    def orphan_during_generation(model, method, path, payload=None):
        if path == "/api/chat":
            library = DocumentLibrary(host._runtime_memory_core())
            (library.root / (p["source_id"] + ".md")).write_bytes(b"synthetic orphan")
        return model_request(model, method, path, payload)
    monkeypatch.setattr(LocalOllama, "_request", orphan_during_generation)
    result = advise(host)
    assert result.status_code == 409 and "suggestion" not in result.get_json()
    assert len(transport["payloads"]) == 1
    assert advise(host).status_code == 400
    assert len(transport["payloads"]) == 1


def test_exact_chunk_advice_no_model_or_remote(tmp_path, transport, monkeypatch):
    host = panel_at(tmp_path)
    preview(host)
    before = snapshot(tmp_path)
    monkeypatch.delenv("ELYSIA_LOCAL_MODEL")
    assert advise(host).status_code == 503 and not transport["requests"]
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", MODEL)
    transport["info"] = {"remote_model": "unavailable", "model_info": {"general.architecture": "fixture"}}
    assert advise(host).status_code == 503
    assert not transport["payloads"] and snapshot(tmp_path) == before


def test_exact_chunk_advice_rechecks_before_model_send(tmp_path, transport, monkeypatch):
    from project_guardian.document_ingestion import DocumentLibrary
    from project_guardian.local_memory_chat import LocalOllama

    host = panel_at(tmp_path)
    p = preview(host)
    transport["answer"] = json.dumps(ADVICE)
    model_request = LocalOllama._request
    def orphan_during_catalog(model, method, path, payload=None):
        if path == "/api/show":
            # An intervening import or orphan after consent but before send
            # must not allow the selected passage to reach the model.
            library = DocumentLibrary(host._runtime_memory_core())
            (library.root / (p["source_id"] + ".md")).write_bytes(b"synthetic orphan")
        return model_request(model, method, path, payload)
    monkeypatch.setattr(LocalOllama, "_request", orphan_during_catalog)
    result = advise(host)
    assert result.status_code == 409 and "suggestion" not in result.get_json()
    assert not transport["payloads"]
