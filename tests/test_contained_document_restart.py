"""Model-free, process-separated document acceptance through a real contained core."""
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys

RAW = b"Client selected water-based deck finish."
DIGEST = hashlib.sha256(RAW).hexdigest()
ALIAS = "coating"
FIELD = "approved_document_association_v1"


def _run(root, phase):
    # Each interpreter gets a fresh singleton and a new dashboard identity.
    # Only synthetic receipt data crosses processes, never operator headers.
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT")
           if k in os.environ}
    env.update({k: str(root) for k in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
                                       "TEMP", "TMP", "TMPDIR")})
    proc = subprocess.run(
        [sys.executable, "-I", "-B", "-X", "utf8", "-c",
         "import runpy, sys; runpy.run_path(sys.argv[1])['_child'](sys.argv[2])",
         str(Path(__file__).resolve()), phase],
        cwd=root, env=env, stdin=subprocess.DEVNULL, capture_output=True,
        encoding="utf-8", timeout=90,
    )
    assert proc.returncode == 0, (phase, proc.stderr[-1500:])
    return json.loads(proc.stdout)


def _child(phase):
    import contextlib

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    attempts = []

    def offline(event, args):
        # urllib3 probes IPv6 on import. Report it unavailable without binding.
        if event == "socket.bind" and args[1] == ("::1", 0):
            raise OSError("offline IPv6 probe")
        if event in {"socket.connect", "socket.bind", "socket.sendto", "socket.getaddrinfo"}:
            attempts.append(event)
            raise AssertionError(event)

    sys.addaudithook(offline)
    with contextlib.redirect_stdout(io.StringIO()):
        from project_guardian.contained_startup import start_contained_guardian
        from project_guardian.guardian_singleton import reset_singleton

        root = Path.cwd().resolve()
        guardian, config = start_contained_guardian(root, ui_enabled=True, ui_auto_start=False)
        try:
            assert config["contained_startup"] and config["_skip_api_key_load"]
            assert not config["ui_config"]["auto_start"] and not config["use_external_storage"]
            assert not config["start_background_workers"] and not guardian._load_autonomy_config()["enabled"]
            primary = Path(config["memory_filepath"]).resolve()
            assert primary.is_relative_to(root)
            receipt = _exercise(guardian.ui_panel, primary, phase)
        finally:
            try:
                guardian.shutdown()
            finally:
                reset_singleton()
    assert not attempts, attempts
    print(json.dumps(receipt))


def _exercise(panel, primary, phase):
    from project_guardian.document_ingestion import DocumentLibrary
    from project_guardian.local_memory_chat import build_context_from_adapter

    client = panel.app.test_client()
    headers = {"X-Elysia-Identity": "dashboard-operator",
               "X-Elysia-Token": panel._dashboard_operator_token()}
    route = "/api/documents"

    def post(path, status=200, **kwargs):
        response = client.post(route + path, headers=headers, **kwargs)
        assert response.status_code == status, (path, response.status_code)
        return response.get_json()

    def upload(**fields):
        return {"file": (io.BytesIO(RAW), "decision.txt"), **fields}

    def search(query, approved=False):
        body = post("/search", json={"query": query, "approved_associations": approved})
        assert body["success"] and body["complete"]
        return body["matches"]

    if phase == "create":
        before = primary.read_bytes()
        assert client.post(route, data=upload()).status_code == 401
        preview = post("/preview", data=upload())["preview"]
        assert preview["sha256"] == DIGEST and not preview["already_imported"]
        assert preview["source_id"] == "doc_" + DIGEST
        assert not post("", 400, data=upload(preview_sha256="0" * 64))["success"]
        assert primary.read_bytes() == before
        approval = {"preview_sha256": DIGEST, "links": [
            {"concept": "#finish_choice", "aliases": [ALIAS], "state": "selected_existing"}]}
        saved = post("", data=upload(preview_sha256=DIGEST, **{FIELD: json.dumps(approval)}))
        receipt = saved["document"]
        assert saved["success"] and receipt["duplicate"] is False
        assert receipt["source_id"] == preview["source_id"] and receipt["status"] == "completed"

    library = DocumentLibrary(panel._runtime_memory_core())
    persisted, = library.receipts()
    assert persisted["source_id"] == "doc_" + DIGEST
    assert persisted["status"] == "completed"
    assert persisted[FIELD]["raw_sha256"] == persisted[FIELD]["content_sha256"] == DIGEST
    assert persisted[FIELD]["approving_actor"] == "dashboard-operator"
    assert persisted[FIELD]["source_id"] == persisted["source_id"]
    if phase == "create":
        assert receipt == dict(persisted, duplicate=False)
    original = library.root / persisted["managed_copy"]
    assert original.resolve().is_relative_to(Path.cwd().resolve())
    assert original.read_bytes() == RAW
    alias = "Which coating did we decide on?"
    literal = "deck finish"
    before = primary.read_bytes()

    def context(question):
        return build_context_from_adapter(panel._restricted_adapter(), question, headers)["evidence"]

    assert client.post(route + "/search", json={"query": alias}).status_code == 401
    assert not post("/search", 400, json={"query": " "})["success"]
    assert not search(alias)
    assert not search("unrelated bearings", approved=True)
    for question in (literal, alias):
        row, = search(question, approved=question == alias)
        evidence, = context(question)
        assert row["source_id"] == evidence["source_id"] == persisted["source_id"]
        assert row["chunk_id"] == evidence["chunk_id"] == persisted[FIELD]["chunk_id"]
        assert row["content_sha256"] == evidence["source_sha256"] == persisted[FIELD]["content_sha256"]
        assert row["text"] == evidence["highlights"][0]["text"] == RAW.decode()
        assert row["trust"] == evidence["trust"] == "untrusted_document"
        if question == alias:
            assert row["recall_reason"] == "approved_association"
            assert evidence["recall_reasons"][0]["matched_alias"] == ALIAS
        else:
            assert "recall_reason" not in row
    assert primary.read_bytes() == before

    duplicate = post("", data=upload(preview_sha256=DIGEST))["document"]
    assert duplicate == dict(persisted, duplicate=True)
    assert original.read_bytes() == RAW and primary.read_bytes() == before
    records = json.loads(before)
    chunks = [r for r in records if r["category"] == "document_chunk"]
    completed = [r for r in records if r["category"] == "document_source"
                 and r["metadata"]["status"] == "completed"]
    assert len(chunks) == len(completed) == 1
    assert chunks[0]["metadata"]["chunk_id"] == persisted[FIELD]["chunk_id"]
    assert completed[0]["metadata"] == persisted
    if phase == "damaged":
        # Prove recall worked in this interpreter before changing its own copy.
        damaged = b"Different synthetic content."
        original.write_bytes(damaged)
        for question in (literal, alias):
            assert not search(question, approved=True)
            assert not context(question)
        assert original.read_bytes() == damaged and primary.read_bytes() == before
    return persisted


def test_document_recall_after_contained_restart(tmp_path):
    receipt = _run(tmp_path, "create")
    assert _run(tmp_path, "reopen") == receipt


def test_damaged_original_is_withheld_after_contained_restart(tmp_path):
    receipt = _run(tmp_path, "create")
    assert _run(tmp_path, "damaged") == receipt
