"""Final managed document freshness on real contained chat, with inert transport."""
import json
import os

import pytest

from project_guardian import local_memory_chat as chat
from project_guardian.document_ingestion import DocumentLibrary, ImportFailure
from test_control_panel_restricted_runtime import _auth, _memory, _panel

TEXT = "Harbor museum facade coating is vermilion."
QUESTION = "What Harbor museum facade coating?"


@pytest.mark.parametrize("timing,change", [
    (phase, fault) for phase in ("generation", "user_append")
    for fault in ("tamper", "missing", "journal_missing", "journal_invalid", "symlink", "unchanged", "unrelated", "start_filename", "chunk_count", "char_count", "page_count", "rebind", "incomplete", "two_docs", "mixed_fact")
] + [("generation", "mixed"), ("user_append", "mixed"), ("user_append", "mixed_healthy"), ("generation", "valid_retry")])
def test_actual_inflight_source_boundary(tmp_path, monkeypatch, timing, change):
    if change == "symlink" and os.name == "nt":
        pytest.skip("synthetic symlink requires platform privilege")
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", "fixture-a:1")
    monkeypatch.setenv("ELYSIA_CONTEXT_BUDGET_TOKENS", "8192")
    path = tmp_path / "memory.json"
    config = {"contained_startup": True, "disposable_root": str(tmp_path)}
    host = _panel(_memory(path), config=config)
    library = DocumentLibrary(host._runtime_memory_core())
    if change == "valid_retry":
        original_save = DocumentLibrary._save
        def fail_completion(self, category, text, meta):
            if category == "document_source" and meta.get("status") == "completed":
                raise OSError("synthetic interrupted completion")
            return original_save(self, category, text, meta)
        with monkeypatch.context() as patch:
            patch.setattr(DocumentLibrary, "_save", fail_completion)
            with pytest.raises(ImportFailure):
                library.import_bytes("first.txt", TEXT.encode())
        # A valid completed retry can retain a chunk from the earlier filename.
    receipt = library.import_bytes("facade.txt", TEXT.encode())
    source = receipt["source_id"]
    managed = library.root / receipt["managed_copy"]
    assert managed.read_bytes() == TEXT.encode()
    if change == "two_docs":
        second_receipt = library.import_bytes("supplier.txt", b"Harbor museum facade coating supplier uses a primer.")
    client = host.app.test_client()
    headers = _auth(host)
    if change.startswith("mixed"):
        result = client.post("/api/restricted/v1/facts", headers=headers,
                             json={"statement": "Harbor museum facade coating supplier is Acme."})
        assert result.status_code == 201
        fact_id = result.get_json()["fact"]["fact_id"]
    created = client.post("/api/conversations", headers=headers, json={"objective": "Review facade"})
    assert created.status_code == 201
    cid = created.get_json()["conversation_id"]
    before = path.read_bytes()
    mutations = []
    captured = []
    observed = []
    def mutate():
        assert not mutations
        mutations.append(change)
        if change in ("tamper", "mixed"):
            managed.write_bytes(b"changed synthetic source")
        elif change == "missing":
            managed.unlink()
        elif change == "symlink":
            alternate = tmp_path / "same-bytes.txt"
            alternate.write_bytes(TEXT.encode())
            managed.unlink()
            managed.symlink_to(alternate)
        elif change == "two_docs":
            (library.root / second_receipt["managed_copy"]).write_bytes(b"changed second synthetic source")
        elif change == "mixed_fact":
            writer_host = _panel(_memory(path), config=config)
            response = writer_host.app.test_client().post(
                "/api/restricted/v1/facts/" + fact_id + "/corrections", headers=_auth(writer_host),
                json={"statement": "Harbor museum facade coating supplier is Bravo."})
            assert response.status_code == 200
        elif change in ("journal_missing", "journal_invalid", "start_filename", "chunk_count", "char_count", "page_count", "rebind", "incomplete"):
            writer = _memory(path)
            rows = writer.dump_all()
            if change == "journal_missing":
                rows = [row for row in rows if row.get("category") != "document_source"]
            elif change == "incomplete":
                rows = [row for row in rows if not (row.get("category") == "document_source" and row["metadata"]["status"] == "completed")]
            else:
                for row in rows:
                    if row.get("category") != "document_source":
                        continue
                    meta = row["metadata"]
                    if change == "start_filename" and row["thought"] == "Document import started":
                        meta["filename"] = "renamed.txt"
                    if change == "rebind":
                        meta.update(file_type=".md", managed_copy=source + ".md", filename="facade.md")
                    if meta["status"] == "completed":
                        if change == "journal_invalid": meta["managed_copy"] = "untrusted.txt"
                        if change == "chunk_count":
                            meta["chunk_count"] += 1
                            meta["chunks_written"] += 1
                        if change == "char_count":
                            meta["char_count"] += 1
                            meta["chars_processed"] += 1
                        if change == "page_count": meta["page_count"] += 1
                if change == "rebind": managed.rename(library.root / (source + ".md"))
            assert writer.restore_records(rows)
        elif change == "unrelated":
            writer = _memory(path)
            writer.remember("An unrelated synthetic note.", priority=1.0)
        observed.append(path.read_bytes())
    def wire(model, method, route, payload=None):
        if route == "/api/tags": return {"models": [{"name": model.model}]}
        if route == "/api/show": return {"model_info": {"general.architecture": "fixture"}}
        assert route == "/api/chat"
        env = json.loads(payload["messages"][1]["content"])
        captured.append(env)
        rows = env["context_bundle"]["evidence"]
        docs = [row for row in rows if row["source_id"] == source]
        assert len(docs) == 1 and docs[0]["highlights"][0]["text"] == TEXT
        citations = [{"source_id": row["source_id"], "revision": row["revision"], "chunk_id": row["chunk_id"]} for row in rows]
        if change.startswith("mixed"):
            assert any(r["source_id"].startswith("fact_") for r in rows)
        if change == "two_docs":
            assert {r["source_id"] for r in rows} == {source, second_receipt["source_id"]}
        if timing == "generation" and not mutations: mutate()
        answer = " ".join(r["highlights"][0]["text"] for r in rows)
        return {"done": True, "model": model.model, "message": {"content": json.dumps({"answer": answer, "citations": citations})}}
    store_type = type(host._conversation_store())
    append = store_type.append_message
    def interleave(store, conversation_id, **kwargs):
        result = append(store, conversation_id, **kwargs)
        if timing == "user_append" and kwargs["role"] == "user" and not mutations:
            mutate()
        return result
    monkeypatch.setattr(chat.LocalOllama, "_request", wire)
    monkeypatch.setattr(store_type, "append_message", interleave)
    response = client.post("/api/chat", headers=headers, json={"message": QUESTION, "use_local_model": True, "conversation_id": cid})
    result = response.get_json()
    assert len(captured) == 1 and mutations == [change]
    saved = host._conversation_store().get(cid)["messages"]
    good = change in ("unchanged", "unrelated", "mixed_healthy", "valid_retry")
    if good:
        assert response.status_code == 200 and result["success"]
        assert TEXT in result["reply"]
        assert [m["role"] for m in saved] == ["user", "assistant"]
        assert {r["source_id"] for r in saved[-1]["source_references"]} == {r["source_id"] for r in captured[0]["context_bundle"]["evidence"]}
        assert result["evidence_supplied"] == captured[0]["context_bundle"]["evidence"]
    else:
        assert response.status_code == 503, result
        assert result["success"] is False and result["reply"] is None
        assert ("fact" if change == "mixed_fact" else "document") in result["error"].casefold() and "unavailable" in result["error"].casefold()
        assert [m["role"] for m in saved] == ["user"]
        assert not result.get("answer_sources")
    assert saved[0]["content"] == QUESTION
    assert path.read_bytes() == observed[0]
    if change not in ("journal_missing", "journal_invalid", "unrelated", "start_filename", "chunk_count", "char_count", "page_count", "rebind", "incomplete", "mixed_fact"):
        assert path.read_bytes() == before
    restored = _panel(_memory(path), config=config)
    view = restored.app.test_client().get("/api/conversations/" + cid, headers=_auth(restored))
    assert view.status_code == 200 and view.get_json()["conversation"]["messages"] == saved
    if change in ("start_filename", "chunk_count", "char_count", "page_count", "rebind", "incomplete"):
        fresh = chat.build_context_from_adapter(restored._restricted_adapter(), QUESTION, {})
        assert source not in {row["source_id"] for row in fresh["evidence"]}
    if change in ("tamper", "missing", "symlink", "mixed"):
        if managed.is_symlink(): managed.unlink()
        managed.write_bytes(TEXT.encode())
        monkeypatch.setenv("ELYSIA_LOCAL_MODEL", "fixture-b:2")
        retry = restored.app.test_client().post("/api/chat", headers=_auth(restored), json={"message": QUESTION, "use_local_model": True, "conversation_id": cid})
        assert retry.status_code == 200 and TEXT in retry.get_json()["reply"]
        assert len(captured) == 2
        assert restored._conversation_store().get(cid)["messages"][:len(saved)] == saved


@pytest.mark.parametrize("mode", ["multi_chunk", "uncited_stale", "no_selected_doc", "assistant_write_error"])
def test_final_read_dedup_and_persistence_error(tmp_path, monkeypatch, mode):
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", "fixture-a:1")
    monkeypatch.setenv("ELYSIA_CONTEXT_BUDGET_TOKENS", "8192")
    path = tmp_path / "memory.json"
    host = _panel(_memory(path), config={"contained_startup": True, "disposable_root": str(tmp_path)})
    library = DocumentLibrary(host._runtime_memory_core())
    raw = ("".join(f"Harbor museum facade coating marker {i}. " for i in range(120))).encode()
    receipt = library.import_bytes("multi.txt", raw)
    source = receipt["source_id"]
    assert receipt["chunk_count"] > 1
    client = host.app.test_client()
    headers = _auth(host)
    cid = client.post("/api/conversations", headers=headers, json={"objective": "Review facade"}).get_json()["conversation_id"]
    before = path.read_bytes()
    captured, reads = [], []
    original_read = DocumentLibrary._read_original
    original_search = DocumentLibrary._verify_search_source
    def observe_read(self, row):
        if captured: reads.append(row["source_id"])
        return original_read(self, row)
    def verify_initial(self, *args, **kwargs):
        assert not captured, "final freshness must not rerank or reextract"
        return original_search(self, *args, **kwargs)
    monkeypatch.setattr(DocumentLibrary, "_read_original", observe_read)
    monkeypatch.setattr(DocumentLibrary, "_verify_search_source", verify_initial)
    def wire(model, method, route, payload=None):
        if route == "/api/tags": return {"models": [{"name": model.model}]}
        if route == "/api/show": return {"model_info": {"general.architecture": "fixture"}}
        assert route == "/api/chat"
        env = json.loads(payload["messages"][1]["content"])
        captured.append(env)
        docs = env["context_bundle"]["evidence"]
        if mode == "no_selected_doc":
            assert not docs
            proposal = {"answer": "Hello again."}
        else:
            assert len(docs) > 1 and {row["source_id"] for row in docs} == {source}
            assert all(row["source_sha256"] != receipt["sha256"] for row in docs)
            if mode == "uncited_stale":
                (library.root / receipt["managed_copy"]).write_bytes(b"changed")
                proposal = {"answer": "A draft without structured citations."}
            else:
                proposal = {"answer": "Harbor museum facade coating markers are documented.", "citations": [{"source_id": source, "revision": 1}]}
        return {"done": True, "model": model.model, "message": {"content": json.dumps(proposal)}}
    monkeypatch.setattr(chat.LocalOllama, "_request", wire)
    if mode == "assistant_write_error":
        from project_guardian import conversation_continuity as cont
        original_write = cont._atomic_write_json
        def fail_assistant(filename, value):
            messages = value.get("messages") or []
            if messages and messages[-1].get("role") == "assistant":
                raise OSError("synthetic write error")
            return original_write(filename, value)
        monkeypatch.setattr(cont, "_atomic_write_json", fail_assistant)
    response = client.post("/api/chat", headers=headers, json={"message": "Hello again." if mode == "no_selected_doc" else QUESTION, "use_local_model": True, "conversation_id": cid})
    result = response.get_json()
    saved = host._conversation_store().get(cid)["messages"]
    assert len(captured) == 1 and path.read_bytes() == before
    if mode in ("uncited_stale", "assistant_write_error"):
        assert response.status_code == 503 and result["reply"] is None
        assert [m["role"] for m in saved] == ["user"]
        assert reads == [source] * (1 if mode == "uncited_stale" else 2)
    else:
        assert response.status_code == 200 and [m["role"] for m in saved] == ["user", "assistant"]
        assert reads == ([source, source] if mode == "multi_chunk" else [])
        if mode == "multi_chunk":
            assert len(saved[-1]["source_references"]) == len(captured[0]["context_bundle"]["evidence"])


@pytest.mark.parametrize("bad_field,value", [("revision", True), ("source_sha256", "0"*64),
    ("chunk_id", "doc_"+"a"*64+":document-v1:0"), ("page", True), ("trust", "trusted"),
    ("filename", "fake.txt")])
def test_final_selected_identity_fail_closed(tmp_path, bad_field, value):
    memory = _memory(tmp_path / "memory.json")
    lib = DocumentLibrary(memory)
    receipt = lib.import_bytes("facade.txt", TEXT.encode())
    from project_guardian.restricted_runtime_adapter import RestrictedRuntimeAdapter, LocalPrincipal, OPERATOR_FACT_PERMISSIONS
    adapter = RestrictedRuntimeAdapter(memory=memory, principals=[LocalPrincipal("dashboard-operator", "offline", OPERATOR_FACT_PERMISSIONS)])
    proofs = {}
    bundle = chat.build_context_from_adapter(adapter, QUESTION, {}, document_proofs=proofs)
    selected = bundle["evidence"]
    assert len(selected) == 1 and set(proofs) == {receipt["source_id"]}
    assert next(iter(proofs.values())) not in json.dumps(bundle)
    chat.verify_selected_evidence(adapter, selected, document_proofs=proofs)
    with pytest.raises(chat.ChatBoundaryError, match="document evidence unavailable"):
        chat.verify_selected_evidence(adapter, selected)  # missing host proof refuses
    selected[0][bad_field] = value
    with pytest.raises(chat.ChatBoundaryError, match="document evidence unavailable"):
        chat.verify_selected_evidence(adapter, selected, document_proofs=proofs)
