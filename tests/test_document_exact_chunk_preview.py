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

from test_document_ai_suggestion import panel_at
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


def test_exact_chunk_rendered_queue(tmp_path):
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
                          "genuine": [first.get_json(), response.get_json(), last.get_json()]}),
        env=dict(os.environ, ELYSIA_TEST_RENDERED_DASHBOARD=str(handler)),
        text=True, capture_output=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert "PASS exact chunk preview" in result.stdout
    assert snapshot(root) == before
