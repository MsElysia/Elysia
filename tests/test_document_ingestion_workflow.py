"""Real local extraction/persistence; no model or network required."""
import hashlib
import io
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
_TESTS = Path(__file__).resolve().parent
if str(_TESTS) not in sys.path:
    sys.path.insert(0, str(_TESTS))

from test_control_panel_restricted_runtime import _auth, _memory, _panel
from project_guardian.document_ingestion import DocumentLibrary, ImportFailure
from project_guardian.local_memory_chat import build_context_from_adapter


FACT = 'The Veridia expedition stores its cobalt compass in the Lumenport observatory.'


def test_text_restart_dedupe_and_grounding(tmp_path):
    memory = _memory(tmp_path / 'memory.json')
    library = DocumentLibrary(memory)
    receipt = library.import_bytes('compass.txt', FACT.encode())
    assert receipt['status'] == 'completed'
    count = len(memory.memory_log)
    assert library.import_bytes('renamed.txt', FACT.encode())['duplicate']
    assert len(memory.memory_log) == count
    restored = DocumentLibrary(_memory(tmp_path / 'memory.json'))
    matches = restored.search('Where is the Veridia compass kept?')
    assert matches[0]['source_id'] == receipt['source_id']
    assert matches[0]['text'] == FACT
    assert (library.root / receipt['managed_copy']).read_bytes() == FACT.encode()
    panel = _panel(restored.memory, config={'contained_startup': True})
    bundle = build_context_from_adapter(panel._restricted_adapter(), 'Where is the Veridia compass kept?', {})
    assert bundle['evidence'][0]['source_id'] == receipt['source_id']
    assert bundle['evidence'][0]['trust'] == 'untrusted_document'
    assert not panel._restricted_adapter().current_fact_snapshots()


def test_pdf_docx_csv_extractors(tmp_path):
    pytest.importorskip('pypdf')
    canvas = pytest.importorskip('reportlab.pdfgen.canvas')
    docx = pytest.importorskip('docx')
    pdf = io.BytesIO()
    c = canvas.Canvas(pdf)
    c.drawString(50, 750, FACT)
    c.showPage()
    c.drawString(50, 750, 'The expedition departure date is 19 November 2026.')
    c.save()
    document = docx.Document()
    document.add_paragraph(FACT)
    word = io.BytesIO()
    document.save(word)
    library = DocumentLibrary(_memory(tmp_path / 'memory.json'))
    for name, raw in [('guide.pdf', pdf.getvalue()), ('guide.docx', word.getvalue()), ('guide.csv', b'item,location\ncompass,Lumenport observatory')]:
        receipt = library.import_bytes(name, raw)
        assert receipt['status'] == 'completed'
        assert library.import_bytes(name, raw)['duplicate']
        # Exercise the authenticated first-party preview digest with real binary
        # fixtures, including a fresh import through the existing Flask route.
        panel = _panel(_memory(tmp_path / (name + '.json')), config={'contained_startup': True})
        preview = panel.app.test_client().post('/api/documents/preview', headers=_auth(panel),
                                               data={'file': (io.BytesIO(raw), name)})
        assert preview.status_code == 200, preview.get_json()
        reviewed = preview.get_json()['preview']
        imported = _reviewed_upload(panel, raw, name, [(_REVIEWED_FIELD, reviewed['sha256'])])
        assert imported.status_code == 200, imported.get_json()
        actual = imported.get_json()['document']
        assert actual['sha256'] == reviewed['sha256'] == hashlib.sha256(raw).hexdigest()
        assert actual['source_id'] == reviewed['source_id']
        assert actual['status'] == 'completed' and actual['duplicate'] is False
    assert any(row['page'] == 2 for row in library.search('departure November'))


@pytest.mark.parametrize('name,raw', [('../escape.txt', b'abc'), ('bad.exe', b'abc'), ('bad.txt', b'\x00binary'), ('bad.pdf', b'%PDF-broken'), ('empty.txt', b''), ('fake.txt', b'%PDF-1.4 pretend')])
def test_unsafe_or_unextractable_never_searchable(tmp_path, name, raw):
    library = DocumentLibrary(_memory(tmp_path / 'memory.json'))
    with pytest.raises(ImportFailure):
        library.import_bytes(name, raw)
    assert not library.search('binary broken pretend')
    assert not any(r['status'] == 'completed' for r in library.receipts())


def test_interrupted_index_retry_and_concurrent_dedupe(tmp_path, monkeypatch):
    library = DocumentLibrary(_memory(tmp_path / 'memory.json'))
    original = library._save
    state = {'failed': False}
    def fail_once(category, text, meta):
        if category == 'document_source' and meta['status'] == 'completed' and not state['failed']:
            state['failed'] = True
            raise OSError('synthetic disk failure')
        original(category, text, meta)
    monkeypatch.setattr(library, '_save', fail_once)
    with pytest.raises(ImportFailure):
        library.import_bytes('guide.txt', FACT.encode())
    assert not library.search('Veridia compass')
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: library.import_bytes('guide.txt', FACT.encode()), range(2)))
    assert sum(r['duplicate'] for r in results) == 1
    assert len([e for e in library.memory.memory_log if e['category'] == 'document_chunk']) == 1


def test_upload_api_requires_operator_and_preserves_sources(tmp_path):
    panel = _panel(_memory(tmp_path / 'memory.json'), config={'contained_startup': True})
    client = panel.app.test_client()
    assert client.post('/api/documents').status_code == 401
    preview = client.post('/api/documents/preview', headers=_auth(panel), data={'file': (io.BytesIO(FACT.encode()), 'guide.txt')})
    assert preview.status_code == 200, preview.get_json()
    body = preview.get_json()['preview']
    assert body['chunk_count'] >= 1
    assert 'Veridia' in body['preview_text']
    assert body['ocr_available'] is False
    response = client.post('/api/documents', headers=_auth(panel), data={'file': (io.BytesIO(FACT.encode()), 'guide.txt')})
    assert response.status_code == 200, response.get_json()
    assert response.get_json()['document']['status'] == 'completed'
    result = client.post('/api/documents/search', headers=_auth(panel), json={'query': 'Veridia compass'})
    assert result.get_json()['matches'][0]['filename'] == 'guide.txt'
    status = client.get('/api/documents', headers=_auth(panel)).get_json()
    assert status['state'] == 'Idle'
    assert status['indexed_chunks'] == 1
    assert len([e for e in status['events'] if e['event'].startswith('Document import') or e['event'].startswith('Document chunks')]) == 2
    assert FACT not in json.dumps(status['events'])
    assert 'blank_console_note' in status
    assert client.get('/api/documents', headers=_auth(panel), environ_overrides={'REMOTE_ADDR': '203.0.113.3'}).status_code == 403



def test_shared_document_admission_and_independent_folder_grant(tmp_path, monkeypatch):
    memory_path = tmp_path / 'memory.json'
    config = {'contained_startup': True, 'memory_filepath': str(memory_path)}
    panel = _panel(_memory(memory_path), config=config)
    client = panel.app.test_client()
    auth = _auth(panel)
    folder = tmp_path / 'selected'
    folder.mkdir()
    (folder / 'compass.txt').write_text(FACT, encoding='utf-8')
    local_payload = {'folder': str(folder), 'query': 'Veridia compass',
                     'authorize_search': True, 'answer_with_local_model': False}
    imported = client.post('/api/documents', headers=auth,
                           data={'file': (io.BytesIO(FACT.encode()), 'guide.txt')})
    assert imported.status_code == 200
    source = imported.get_json()['document']['source_id']
    accepted = client.post('/api/local-documents/search', headers=auth, json=local_payload)
    assert accepted.status_code == 200
    assert accepted.get_json()['match_count'] > 0
    assert accepted.get_json()['authorization_inherited'] is False
    before = memory_path.read_bytes()
    endpoints = [
        ('GET', '/api/documents'), ('POST', '/api/documents'),
        ('POST', '/api/documents/preview'), ('POST', '/api/documents/search'),
        ('POST', '/api/local-documents/search'),
    ]
    def forbidden(*args, **kwargs):
        pytest.fail('denied document request accessed protected state')
    from project_guardian import local_documents_search
    with monkeypatch.context() as denied:
        denied.setattr(panel, '_runtime_memory_core', forbidden)
        denied.setattr(local_documents_search, 'search_local_documents', forbidden)
        for method, endpoint in endpoints:
            for headers, peer, expected in [
                ({}, '127.0.0.1', 401),
                ({**auth, 'X-Elysia-Token': 'wrong'}, '127.0.0.1', 401),
                (auth, '192.0.2.7', 403),
            ]:
                result = client.open(endpoint, method=method, data='not-json',
                                     content_type='application/json', headers=headers,
                                     environ_overrides={'REMOTE_ADDR': peer})
                assert result.status_code == expected
                assert result.get_json()['success'] is False
        for grant in (None, False, 1, 'true'):
            result = client.post('/api/local-documents/search', headers=auth,
                                 json={**local_payload, 'authorize_search': grant})
            assert result.status_code == 403
            assert result.get_json()['executed'] is False
            assert result.get_json()['authorization_inherited'] is False

    exposed = _panel(_memory(memory_path), host='0.0.0.0', config=config)
    for method, endpoint in endpoints:
        result = exposed.app.test_client().open(endpoint, method=method, headers=_auth(exposed),
                                               data='not-json', content_type='application/json')
        assert result.status_code == 403
    assert memory_path.read_bytes() == before
    reopened = _panel(_memory(memory_path), config=config)
    client = reopened.app.test_client()
    result = client.post('/api/documents/search', headers=_auth(reopened),
                         json={'query': 'Veridia compass'})
    assert result.get_json()['matches'][0]['source_id'] == source
    assert client.post('/api/local-documents/search', headers=_auth(reopened),
                       json={**local_payload, 'authorize_search': False}).status_code == 403
    assert memory_path.read_bytes() == before
    assert (folder / 'compass.txt').read_text(encoding='utf-8') == FACT


def _seed_hard_link(sentinel, planted):
    """Place a same-volume hard link, not a symlink, in the managed area."""
    sentinel.write_bytes(b'outside-library-sentinel-must-survive')
    planted.parent.mkdir(parents=True, exist_ok=True)
    os.link(sentinel, planted)
    assert planted.samefile(sentinel)


def test_preview_never_overwrites_or_deletes_preexisting_hardlink(tmp_path):
    library = DocumentLibrary(_memory(tmp_path / 'memory.json'))
    raw = FACT.encode('utf-8')
    source = 'doc_' + hashlib.sha256(raw).hexdigest()
    planted = library.root / ('_preview_' + source + '.txt')
    sentinel = tmp_path / 'outside-preview-sentinel.txt'
    _seed_hard_link(sentinel, planted)

    preview = library.preview_bytes('compass.txt', raw)
    assert preview['source_id'] == source
    assert 'Veridia expedition' in preview['preview_text']
    assert sentinel.read_bytes() == b'outside-library-sentinel-must-survive'
    assert planted.samefile(sentinel)
    assert not list(library.root.glob('.extract-*'))


def test_import_never_overwrites_preexisting_worker_output_hardlink(tmp_path):
    library = DocumentLibrary(_memory(tmp_path / 'memory.json'))
    raw = FACT.encode('utf-8')
    source = 'doc_' + hashlib.sha256(raw).hexdigest()
    planted = library.root / (source + '.extracted.json')
    sentinel = tmp_path / 'outside-import-sentinel.json'
    _seed_hard_link(sentinel, planted)

    receipt = library.import_bytes('compass.txt', raw)
    assert receipt['status'] == 'completed'
    assert (library.root / receipt['managed_copy']).read_bytes() == raw
    assert sentinel.read_bytes() == b'outside-library-sentinel-must-survive'
    assert planted.samefile(sentinel)
    assert not list(library.root.glob('.extract-*'))


def test_worker_refuses_to_replace_existing_output_file(tmp_path):
    library = DocumentLibrary(_memory(tmp_path / 'memory.json'))
    raw = FACT.encode('utf-8')
    source = tmp_path / 'input.txt'
    output = tmp_path / 'preexisting-output.json'
    source.write_bytes(raw)
    output.write_bytes(b'existing-output-sentinel')
    with pytest.raises(ImportFailure):
        library._run_extract_worker(source, '.txt', output, len(raw))
    assert output.read_bytes() == b'existing-output-sentinel'


def test_model_status_does_not_confuse_configuration_with_connectivity(tmp_path, monkeypatch):
    from project_guardian.local_memory_chat import LocalOllama, ChatBoundaryError
    monkeypatch.setenv('ELYSIA_LOCAL_MODEL', 'test-local:1')
    panel = _panel(_memory(tmp_path / 'memory.json'), config={'contained_startup': True})
    def fail(self):
        raise ChatBoundaryError('Ollama disconnected')
    monkeypatch.setattr(LocalOllama, 'installed_models', fail)
    status = panel.app.test_client().get('/api/local-model/status', headers=_auth(panel)).get_json()
    assert status['configured'] and not status['connected'] and not status['available']
    monkeypatch.setattr(LocalOllama, 'installed_models', lambda self: ['test-local:1'])
    assert panel.app.test_client().get('/api/local-model/status', headers=_auth(panel)).get_json()['available']


def test_first_homepage_send_persists_without_start_new(tmp_path, monkeypatch):
    from project_guardian import local_memory_chat as chat
    monkeypatch.setenv('ELYSIA_LOCAL_MODEL', 'test-local:1')
    captured = []

    def ordinary_greeting(model, messages, *, json_mode=False):
        assert model.model == 'test-local:1' and json_mode is True
        captured.append(json.loads(messages[-1]['content']))
        # Ordinary chat does not cite supplied memory evidence.
        return '{"answer":"Hello from the test model."}'

    monkeypatch.setattr(chat.LocalOllama, 'generate', ordinary_greeting)
    config = {'contained_startup': True, 'disposable_root': str(tmp_path)}
    memory_path = tmp_path / 'memory.json'
    panel = _panel(_memory(memory_path), config=config)
    raw = b'Hello Elysia. This is synthetic evidence for the greeting test.'
    receipt = DocumentLibrary(panel._runtime_memory_core()).import_bytes('hello.txt', raw)
    assert receipt['status'] == 'completed'
    assert receipt['sha256'] == hashlib.sha256(raw).hexdigest()
    before = memory_path.read_bytes()
    response = panel.app.test_client().post('/api/chat', headers=_auth(panel), json={
        'message': 'Hello Elysia', 'use_local_model': True,
    })
    assert response.status_code == 200, response.get_json()
    result = response.get_json()
    assert result['success'] is True and result['provider'] == 'local-ollama'
    assert result['kind'] == 'generated_local_model'
    assert result['reply'] == 'Hello from the test model.'
    assert result['tools_executed'] == []
    assert result['memory_written'] is False
    assert result['authorization_inherited'] is False
    assert result['calculator_authorized_this_request'] is False
    assert len(captured) == 1
    payload = captured[0]
    assert payload['question'] == 'Hello Elysia'
    assert payload['recent_conversation'] == []
    assert payload['continuity']['authorization_state'] == 'none'
    capabilities = {row['name']: row for row in payload['capabilities']}
    assert capabilities['calculator.labor']['authorized'] is False
    assert capabilities['local.documents.search']['authorized'] is False
    # Prove the matching document really reached the model. Supplied context
    # is not a citation: an ordinary greeting must not invent answer refs.
    rows = payload['context_bundle']['evidence']
    assert len(rows) == 1
    assert rows[0]['source_id'] == receipt['source_id']
    assert rows[0]['filename'] == 'hello.txt'
    assert rows[0]['source_sha256'] == receipt['sha256']
    assert rows[0]['highlights'][0]['text'] == raw.decode('utf-8')
    assert result['evidence_supplied'] == rows
    assert result['answer_sources'] == []
    cid = result['conversation_id']
    assert cid
    restored = _panel(_memory(memory_path), config=config)
    saved = restored.app.test_client().get('/api/conversations/' + cid, headers=_auth(restored))
    assert saved.status_code == 200, saved.get_json()
    history = saved.get_json()['conversation']['messages']
    assert [m['role'] for m in history] == ['user', 'assistant']
    assert history[0]['content'] == 'Hello Elysia'
    assert history[1]['content'] == 'Hello from the test model.'
    assert history[1].get('source_references', []) == []
    assert memory_path.read_bytes() == before
    assert (tmp_path / 'documents' / receipt['managed_copy']).read_bytes() == raw


def test_failed_history_write_cannot_report_success(tmp_path, monkeypatch):
    from project_guardian import local_memory_chat as chat
    from project_guardian.conversation_continuity import ConversationStore
    monkeypatch.setenv('ELYSIA_LOCAL_MODEL', 'test-local:1')
    monkeypatch.setattr(chat.LocalOllama, 'generate', lambda self, messages, **kw: '{"answer":"A real-shaped reply."}')
    def fail(*args, **kwargs):
        raise OSError('synthetic full disk')
    monkeypatch.setattr(ConversationStore, 'append_message', fail)
    panel = _panel(_memory(tmp_path / 'memory.json'), config={'contained_startup': True, 'disposable_root': str(tmp_path)})
    response = panel.app.test_client().post('/api/chat', headers=_auth(panel), json={'message': 'Hello Elysia', 'use_local_model': True})
    assert response.status_code == 503
    assert response.get_json()['success'] is False
    assert response.get_json()['conversation_saved'] is False


def test_real_document_duplicates_do_not_hide_conflicting_source_after_restart(tmp_path):
    """Distinct source bytes can decode to identical chunks (line endings)."""
    from itertools import product
    from project_guardian.local_memory_chat import canonical, EVIDENCE_BYTE_CAP

    def variants(location):
        lines = [
            f"Zircon beacon location {location}.", "Survey notes.",
            "Equipment inventory.", "Archive copy.", "End of record.",
        ]
        for separators in product(("\n", "\r\n"), repeat=4):
            text = "".join(line + separator for line, separator in zip(lines, separators)) + lines[-1]
            yield text.encode("utf-8")

    # Fix the stable source-ID tie break so canonical's first six matches
    # really are all duplicate text, rather than relying on import order.
    digest_key = lambda raw: hashlib.sha256(raw).hexdigest()
    duplicate_bytes = sorted(variants("Cedar Pier"), key=digest_key)[:8]
    conflict_bytes = max(variants("Basalt Point"), key=digest_key)
    assert max(map(digest_key, duplicate_bytes)) < digest_key(conflict_bytes)
    query = "Zircon beacon location"
    path = tmp_path / "memory.json"
    library = DocumentLibrary(_memory(path))
    receipts = [
        library.import_bytes(f"copy-{i}.txt", raw)
        for i, raw in enumerate(duplicate_bytes)
    ]
    conflict = library.import_bytes("different-survey.txt", conflict_bytes)
    assert all(row["status"] == "completed" and not row["duplicate"]
               for row in receipts + [conflict])
    all_ids = {row["source_id"] for row in receipts + [conflict]}
    assert len(all_ids) == 9

    restored = DocumentLibrary(_memory(path))
    assert {row["source_id"] for row in restored.receipts()} == all_ids
    panel = _panel(restored.memory, config={"contained_startup": True})
    before = path.read_bytes()
    ordinary = restored.search(query)
    assert len(ordinary) == 6
    assert len({row["text"] for row in ordinary}) == 1
    assert conflict["source_id"] not in {row["source_id"] for row in ordinary}
    distinct = restored.search(query, context_distinct=True)
    assert len(distinct) == 2
    assert distinct[0]["source_id"] == receipts[0]["source_id"]
    assert distinct[1]["source_id"] == conflict["source_id"]
    adapter = panel._restricted_adapter()
    bundle = build_context_from_adapter(adapter, query, {})
    evidence = bundle["evidence"]
    assert [row["source_id"] for row in evidence] == [
        receipts[0]["source_id"], conflict["source_id"],
    ]
    assert "Cedar Pier" in evidence[0]["highlights"][0]["text"]
    assert "Basalt Point" in evidence[1]["highlights"][0]["text"]
    assert [row["source_sha256"] for row in evidence] == [
        row["content_sha256"] for row in distinct
    ]
    assert [row["chunk_id"] for row in evidence] == [row["chunk_id"] for row in distinct]
    assert all(row["trust"] == "untrusted_document" and row["revision"] == 1
               for row in evidence)
    assert len(canonical(evidence).encode("utf-8")) <= EVIDENCE_BYTE_CAP
    assert build_context_from_adapter(adapter, query, {}) == bundle
    assert path.read_bytes() == before
    for receipt, raw in zip(receipts + [conflict], duplicate_bytes + [conflict_bytes]):
        assert (restored.root / receipt["managed_copy"]).read_bytes() == raw



def test_context_document_candidates_filter_bad_metadata_before_cap(tmp_path):
    library = DocumentLibrary(_memory(tmp_path / "memory.json"))
    text = "Veridia beacon location is Cedar Pier."
    legitimate = library.import_bytes("survey.txt", text.encode("utf-8"))
    # Synthetic completed records with diagnostic/malformed metadata are
    # present in the same store, not just a patched search return.
    for i in range(7):
        source = f"aaa_diagnostic_{i}"
        library._save("document_source", "Synthetic completed receipt", {
            "source_id": source, "status": "completed",
        })
        library._save("document_chunk", text, {
            "source_id": source, "chunk_id": source + ":1",
            "content_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "filename": "diagnostic.txt", "page": 1,
            "collection": " Diagnostic-Logs " if i % 2 else ["diagnostic_logs"],
        })
    library._save("document_chunk", text, {
        "source_id": ["malformed"], "chunk_id": "aaa_invalid",
        "content_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "filename": "malformed.txt", "page": 1,
    })
    matches = library.search("Veridia beacon location", context_distinct=True)
    assert [row["source_id"] for row in matches] == [legitimate["source_id"]]


# EA-11A-B-DOC1: real authenticated import, not a simulated tagged chunk.
_DOC_TEXT = 'Client selected water-based deck finish.'
_DOC_QUERY = 'Which coating did we decide on?'
_DOC_ALIAS_QUERY = 'Which coating?'
_DOC_OTHER_QUERY = 'opaque acrylic'
_DOC_FIELD = 'approved_document_association_v1'
_DOC_LINK = {'concept': '#finish_choice', 'aliases': ['coating'], 'state': 'selected_existing'}


def _doc_approval(raw, links=None):
    return {'preview_sha256': hashlib.sha256(raw).hexdigest(),
            'links': [_DOC_LINK] if links is None else links}


def _tagged_upload(panel, raw, approval, *, headers=None):
    return panel.app.test_client().post(
        '/api/documents', headers=_auth(panel) if headers is None else headers,
        data={'file': (io.BytesIO(raw), 'decision.txt'), _DOC_FIELD: json.dumps(approval)},
    )


def _assert_recall_queries_are_distinct():
    from project_guardian.context_vocabulary import expansion_terms, related_match
    from project_guardian.local_memory_chat import _context_tokens

    text_tokens = set(_context_tokens(_DOC_TEXT))
    assert not text_tokens & set(_context_tokens(_DOC_QUERY))
    assert set(_context_tokens(_DOC_ALIAS_QUERY)) == {'coating'}
    assert not text_tokens & set(_context_tokens(_DOC_ALIAS_QUERY))
    assert expansion_terms(_DOC_ALIAS_QUERY) is None
    assert expansion_terms(_DOC_QUERY) == ({'choose', 'coating'}, set())
    assert related_match(expansion_terms(_DOC_QUERY), _DOC_TEXT) == ('choose', 'coating')


def _doc_identity(raw):
    digest = hashlib.sha256(raw).hexdigest()
    source = 'doc_' + digest
    return source, f'{source}:document-v1:0', digest


def _assert_doc_row(bundle, raw, filename, *, approved=False, related=False, tokens=()):
    """Exact source provenance, never merely a nonempty result or a tag-like word."""
    source, chunk, digest = _doc_identity(raw)
    row, = bundle['evidence']
    assert row['source_id'] == source
    assert row['chunk_id'] == chunk
    assert row['source_sha256'] == digest
    assert row['revision'] == 1 and row['trust'] == 'untrusted_document'
    assert row['filename'] == filename and row['page'] == 1
    assert row['highlights'] == [{'highlight_id': chunk, 'text': raw.decode()}]
    assert row['matched_tokens'] == list(tokens)
    assert 'project_id' not in row and 'project_ids' not in row
    if approved:
        assert row['recall_reasons'] == [{
            'type': 'approved_semantic_tag', 'concept': 'finish_choice', 'matched_alias': 'coating',
            'project_id': None, 'method': 'authenticated_operator', 'rule_version': 'document-tags-v1',
        }]
    else:
        assert 'recall_reasons' not in row
    if related:
        assert row['related_terms'] == ['choose', 'coating']
    else:
        assert 'related_terms' not in row


def _assert_unapproved_related(panel, raw, filename):
    _assert_recall_queries_are_distinct()
    adapter = panel._restricted_adapter()
    _assert_doc_row(build_context_from_adapter(adapter, _DOC_QUERY, {}),
                    raw, filename, related=True)
    assert build_context_from_adapter(adapter, _DOC_ALIAS_QUERY, {})['evidence'] == []


def _assert_approved_receipt(receipt, raw):
    source, chunk, digest = _doc_identity(raw)
    assert receipt['status'] == 'completed' and not receipt['duplicate']
    assert receipt['source_id'] == source and receipt['sha256'] == digest
    assert receipt['chunk_count'] == 1 and receipt['chunks_written'] == 1
    assert receipt[_DOC_FIELD] == {
        'raw_sha256': digest, 'source_id': source, 'chunk_id': chunk,
        'content_sha256': digest, 'approving_actor': 'dashboard-operator',
        'method': 'authenticated_operator', 'rule_version': 'document-tags-v1',
        'links': [{'concept': 'finish_choice', 'aliases': ['coating'], 'state': 'selected_existing'}],
    }


def _assert_both_queries_empty(panel):
    adapter = panel._restricted_adapter()
    for query in (_DOC_QUERY, _DOC_ALIAS_QUERY):
        assert build_context_from_adapter(adapter, query, {})['evidence'] == []


def test_approved_document_association_fresh_context_and_model_payload(tmp_path, monkeypatch):
    from project_guardian.local_memory_chat import (
        EVIDENCE_BYTE_CAP, EVIDENCE_ITEM_CAP, LocalOllama, ManualAuthorization,
        _context_tokens, canonical, converse_bundle,
    )
    raw = _DOC_TEXT.encode()
    assert not set(_context_tokens(_DOC_TEXT)) & set(_context_tokens(_DOC_QUERY))
    _assert_recall_queries_are_distinct()
    # The unapproved store is a positive ordinary-related control AND a
    # strict negative alias-only control, against the same raw document.
    (tmp_path / 'baseline').mkdir()
    (tmp_path / 'approved').mkdir()
    baseline = _panel(_memory(tmp_path / 'baseline' / 'memory.json'),
                      config={'contained_startup': True})
    ordinary = baseline.app.test_client().post('/api/documents', headers=_auth(baseline),
        data={'file': (io.BytesIO(raw), 'decision.txt')})
    assert ordinary.status_code == 200, ordinary.get_json()
    ordinary_receipt = ordinary.get_json()['document']
    assert ordinary_receipt['source_id'] == _doc_identity(raw)[0]
    assert ordinary_receipt['status'] == 'completed' and _DOC_FIELD not in ordinary_receipt
    baseline_path = tmp_path / 'baseline' / 'memory.json'
    baseline = _panel(_memory(baseline_path), config={'contained_startup': True})
    baseline_before = baseline_path.read_bytes()
    assert (DocumentLibrary(baseline._runtime_memory_core()).root /
            ordinary_receipt['managed_copy']).read_bytes() == raw
    _assert_unapproved_related(baseline, raw, 'decision.txt')
    assert baseline_path.read_bytes() == baseline_before
    path = tmp_path / 'approved' / 'memory.json'
    panel = _panel(_memory(path), config={'contained_startup': True})
    preview = panel.app.test_client().post('/api/documents/preview', headers=_auth(panel),
        data={'file': (io.BytesIO(raw), 'decision.txt')}).get_json()['preview']
    assert preview['chunk_count'] == 1
    response = _tagged_upload(panel, raw, {'preview_sha256': preview['sha256'], 'links': [_DOC_LINK]})
    assert response.status_code == 200, response.get_json()
    receipt = response.get_json()['document']
    _assert_approved_receipt(receipt, raw)
    assert preview['source_id'] == receipt['source_id'] and preview['sha256'] == _doc_identity(raw)[2]
    association = receipt[_DOC_FIELD]
    assert association['approving_actor'] == 'dashboard-operator'
    assert association['raw_sha256'] == preview['sha256']
    assert association['content_sha256'] == hashlib.sha256(raw).hexdigest()
    assert association['source_id'] == receipt['source_id']
    restored = _panel(_memory(path), config={'contained_startup': True})
    before = path.read_bytes()
    library = DocumentLibrary(restored._runtime_memory_core())
    assert (library.root / receipt['managed_copy']).read_bytes() == raw
    assert library.search(_DOC_QUERY) == []  # ordinary document search remains lexical
    assert library.search(_DOC_ALIAS_QUERY) == []
    assert library.search('deck finish')[0]['source_id'] == receipt['source_id']
    bundle = build_context_from_adapter(restored._restricted_adapter(), _DOC_QUERY, {})
    assert [row['source_id'] for row in bundle['evidence']] == [receipt['source_id']]
    row = bundle['evidence'][0]
    assert row['chunk_id'] == association['chunk_id']
    assert row['source_sha256'] == association['content_sha256']
    assert row['highlights'][0]['text'] == _DOC_TEXT
    assert row['revision'] == 1 and row['trust'] == 'untrusted_document'
    assert row['matched_tokens'] == []
    assert row['recall_reasons'] == [{
        'type': 'approved_semantic_tag', 'concept': 'finish_choice', 'matched_alias': 'coating',
        'project_id': None, 'method': 'authenticated_operator', 'rule_version': 'document-tags-v1',
    }]
    _assert_doc_row(bundle, raw, 'decision.txt', approved=True)
    alias_bundle = build_context_from_adapter(restored._restricted_adapter(), _DOC_ALIAS_QUERY, {})
    _assert_doc_row(alias_bundle, raw, 'decision.txt', approved=True)
    for evidence_bundle in (bundle, alias_bundle):
        assert len(evidence_bundle['evidence']) <= EVIDENCE_ITEM_CAP
        assert len(canonical(evidence_bundle['evidence']).encode()) <= EVIDENCE_BYTE_CAP
    assert build_context_from_adapter(restored._restricted_adapter(), 'Where is the telescope?', {})['evidence'] == []
    captured = []
    def fake_generate(model, messages, *, json_mode=False):
        captured.append(json.loads(messages[-1]['content']))
        return json.dumps({'answer': 'Synthetic source reply.'})
    monkeypatch.setattr(LocalOllama, 'generate', fake_generate)
    result = converse_bundle(bundle, _DOC_QUERY, ManualAuthorization(
        'doc-association-fixture', True, True, frozenset({'local.chat', 'memory.read'})
    ), LocalOllama('fixture-model'), recent=())
    assert captured[0]['context_bundle'] == bundle
    assert result['tools_executed'] == [] and result['memory_written'] is False
    alias_result = converse_bundle(alias_bundle, _DOC_ALIAS_QUERY, ManualAuthorization(
        'doc-association-fixture', True, True, frozenset({'local.chat', 'memory.read'})
    ), LocalOllama('fixture-model'), recent=())
    assert captured[1]['context_bundle'] == alias_bundle
    assert alias_result['tools_executed'] == [] and alias_result['memory_written'] is False
    assert path.read_bytes() == before


@pytest.mark.parametrize('invalid', ['candidate', 'wrong-sha', 'project', 'extra', 'null', 'empty', 'duplicate-alias', 'multi-chunk', 'unauthorized'])
def test_document_approval_rejects_before_authoritative_writes(tmp_path, invalid):
    path = tmp_path / 'memory.json'
    panel = _panel(_memory(path), config={'contained_startup': True})
    raw = _DOC_TEXT.encode() if invalid != 'multi-chunk' else b'word ' * 500
    approval = _doc_approval(raw)
    if invalid == 'candidate':
        approval['links'] = [{**_DOC_LINK, 'state': 'candidate_proposed'}]
    elif invalid == 'wrong-sha':
        approval['preview_sha256'] = '0' * 64
    elif invalid == 'project':
        approval['links'] = [{**_DOC_LINK, 'project_id': 'larkspur'}]
    elif invalid == 'extra':
        approval['links'] = [{**_DOC_LINK, 'approving_actor': 'dashboard-operator'}]
    elif invalid == 'null':
        approval = None
    elif invalid == 'empty':
        approval['links'] = []
    elif invalid == 'duplicate-alias':
        approval['links'] = [{**_DOC_LINK, 'aliases': ['coating', 'Coating']}]
    before = path.read_bytes() if path.exists() else None
    response = _tagged_upload(panel, raw, approval, headers={} if invalid == 'unauthorized' else None)
    assert response.status_code == (401 if invalid == 'unauthorized' else 400), response.get_json()
    assert (path.read_bytes() if path.exists() else None) == before
    library = DocumentLibrary(panel._runtime_memory_core())
    assert not library.receipts()
    assert not list(library.root.glob('doc_*'))
    _assert_both_queries_empty(panel)


def test_document_approval_cannot_retag_duplicate_or_interrupted_import(tmp_path, monkeypatch):
    path = tmp_path / 'memory.json'
    panel = _panel(_memory(path), config={'contained_startup': True})
    library = DocumentLibrary(panel._runtime_memory_core())
    raw = _DOC_TEXT.encode()
    old = library.import_bytes('original.txt', raw)
    before = path.read_bytes()
    assert _tagged_upload(panel, raw, _doc_approval(raw)).status_code == 400
    assert path.read_bytes() == before
    _assert_unapproved_related(panel, raw, 'original.txt')
    assert {r['source_id'] for r in library.receipts()} == {old['source_id']}
    assert path.read_bytes() == before
    assert library.import_bytes('renamed.txt', raw)['duplicate']
    assert path.read_bytes() == before
    assert (library.root / old['managed_copy']).read_bytes() == raw
    assert old['source_id'] == _doc_identity(raw)[0] and _DOC_FIELD not in old
    _assert_unapproved_related(panel, raw, 'original.txt')
    assert {r['source_id'] for r in library.receipts()} == {old['source_id']}
    assert path.read_bytes() == before
    other = b'Customer chose an opaque acrylic.'
    other_id, _, _ = _doc_identity(other)
    from project_guardian.local_memory_chat import _context_tokens
    assert not set(_context_tokens(other.decode())) & set(_context_tokens(_DOC_ALIAS_QUERY))
    original = DocumentLibrary._save
    def fail_completion(self, category, text, meta):
        if category == 'document_source' and meta.get('status') == 'completed':
            raise OSError('synthetic interrupted completion')
        return original(self, category, text, meta)
    monkeypatch.setattr(DocumentLibrary, '_save', fail_completion)
    response = _tagged_upload(panel, other, _doc_approval(other))
    assert response.status_code == 400
    interrupted_before = path.read_bytes()
    _assert_unapproved_related(panel, raw, 'original.txt')
    assert build_context_from_adapter(panel._restricted_adapter(), _DOC_OTHER_QUERY, {})['evidence'] == []
    interrupted = {r['source_id']: r for r in library.receipts()}
    assert set(interrupted) == {old['source_id'], other_id}
    assert interrupted[other_id]['status'] != 'completed'
    assert _DOC_FIELD not in interrupted[other_id]
    assert path.read_bytes() == interrupted_before
    monkeypatch.setattr(DocumentLibrary, '_save', original)
    before = path.read_bytes()
    assert _tagged_upload(panel, other, _doc_approval(other)).status_code == 400
    assert path.read_bytes() == before
    _assert_unapproved_related(panel, raw, 'original.txt')
    assert build_context_from_adapter(panel._restricted_adapter(), _DOC_OTHER_QUERY, {})['evidence'] == []
    assert path.read_bytes() == before
    retried = library.import_bytes('decision.txt', other)
    assert retried['status'] == 'completed' and retried['source_id'] == other_id
    assert _DOC_FIELD not in retried
    assert (library.root / retried['managed_copy']).read_bytes() == other
    assert (library.root / old['managed_copy']).read_bytes() == raw
    restored = _panel(_memory(path), config={'contained_startup': True})
    after_retry = path.read_bytes()
    _assert_unapproved_related(restored, raw, 'original.txt')
    _assert_doc_row(build_context_from_adapter(restored._restricted_adapter(), _DOC_OTHER_QUERY, {}),
                    other, 'decision.txt', tokens=('acrylic', 'opaque'))
    assert path.read_bytes() == after_retry


@pytest.mark.parametrize('field', ['source_id', 'chunk_id', 'content_sha256', 'raw_sha256', 'approving_actor', 'state', 'incomplete', 'text'])
def test_document_approval_persisted_mismatch_is_not_associative_evidence(tmp_path, field):
    path = tmp_path / 'memory.json'
    panel = _panel(_memory(path), config={'contained_startup': True})
    raw = _DOC_TEXT.encode()
    response = _tagged_upload(panel, raw, _doc_approval(raw))
    assert response.status_code == 200, response.get_json()
    original_receipt = response.get_json()['document']
    _assert_approved_receipt(original_receipt, raw)
    _assert_recall_queries_are_distinct()
    restored = _panel(_memory(path), config={'contained_startup': True})
    before_corruption = path.read_bytes()
    for query in (_DOC_QUERY, _DOC_ALIAS_QUERY):
        _assert_doc_row(build_context_from_adapter(restored._restricted_adapter(), query, {}),
                        raw, 'decision.txt', approved=True)
    assert path.read_bytes() == before_corruption
    records = json.loads(path.read_text(encoding='utf-8'))
    receipt = next(e['metadata'] for e in records if e['category'] == 'document_source'
                   and e['metadata']['status'] == 'completed')
    if field == 'incomplete':
        receipt['status'] = 'processing'
    elif field == 'state':
        receipt[_DOC_FIELD]['links'][0]['state'] = 'candidate_proposed'
    elif field == 'text':
        next(e for e in records if e['category'] == 'document_chunk')['thought'] = 'Different synthetic evidence.'
    else:
        receipt[_DOC_FIELD][field] = 'invalid'
    path.write_text(json.dumps(records), encoding='utf-8')
    restored = _panel(_memory(path), config={'contained_startup': True})
    before = path.read_bytes()
    if field in ('incomplete', 'text'):
        _assert_both_queries_empty(restored)
        assert build_context_from_adapter(restored._restricted_adapter(), 'deck finish', {})['evidence'] == []
    else:
        _assert_unapproved_related(restored, raw, 'decision.txt')
    assert (DocumentLibrary(restored._runtime_memory_core()).root /
            original_receipt['managed_copy']).read_bytes() == raw
    assert path.read_bytes() == before


def test_tagged_document_does_not_enter_recognized_explicit_project(tmp_path):
    panel = _panel(_memory(tmp_path / 'memory.json'), config={'contained_startup': True})
    raw = _DOC_TEXT.encode()
    response = _tagged_upload(panel, raw, _doc_approval(raw))
    assert response.status_code == 200, response.get_json()
    adapter = panel._restricted_adapter()
    fact = adapter.handle('POST', '/api/restricted/v1/facts', headers=_auth(panel), body={
        'statement': 'Owner approved acrylic for the surface.',
        'approved_semantic_links_v1': [{**_DOC_LINK, 'project_id': 'larkspur'}],
    })
    assert fact.status == 201, fact.body
    q = 'Which coating for project Larkspur?'
    bundle = build_context_from_adapter(adapter, q, {})
    assert [row['source_id'] for row in bundle['evidence']] == [fact.body['fact']['fact_id']]



@pytest.mark.parametrize('distractors', [5, 6])
def test_document_association_survives_lexical_prefilter(tmp_path, monkeypatch, distractors):
    from project_guardian.local_memory_chat import (
        EVIDENCE_BYTE_CAP, EVIDENCE_ITEM_CAP, LocalOllama, ManualAuthorization,
        canonical, converse_bundle,
    )
    path = tmp_path / 'memory.json'
    panel = _panel(_memory(path), config={'contained_startup': True})
    raw = _DOC_TEXT.encode()
    preview = panel.app.test_client().post('/api/documents/preview', headers=_auth(panel),
        data={'file': (io.BytesIO(raw), 'decision.txt')}).get_json()['preview']
    response = _tagged_upload(panel, raw, {'preview_sha256': preview['sha256'], 'links': [_DOC_LINK]})
    assert response.status_code == 200, response.get_json()
    receipt = response.get_json()['document']
    noise_ids = []
    for i in range(distractors):
        noise = f'Which coating did we decide on? Index card {i}: unrelated reference, no selected finish.'
        response = panel.app.test_client().post('/api/documents', headers=_auth(panel),
            data={'file': (io.BytesIO(noise.encode()), f'noise-{i}.txt')})
        assert response.status_code == 200, response.get_json()
        noise_ids.append(response.get_json()['document']['source_id'])
    restored = _panel(_memory(path), config={'contained_startup': True})
    library = DocumentLibrary(restored._runtime_memory_core())
    before = path.read_bytes()
    ordinary = library.search(_DOC_QUERY)
    assert len(ordinary) == distractors
    assert {row['source_id'] for row in ordinary} == set(noise_ids)
    hits = library.search(_DOC_QUERY, context_distinct=True)
    assert len(hits) == 6
    assert [row['source_id'] for row in hits[:-1]] == sorted(noise_ids)[:5]
    assert hits[-1]['source_id'] == receipt['source_id']
    assert hits[-1]['score'] == 0.85
    assert hits[-1]['recall_reasons'][0]['matched_alias'] == 'coating'
    assert library.search(_DOC_QUERY, limit=0, context_distinct=True) == []
    assert [row['source_id'] for row in library.search(
        _DOC_QUERY, limit=1, context_distinct=True)] == [receipt['source_id']]
    assert library.search(_DOC_QUERY, limit=1)[0]['source_id'] in noise_ids
    assert library.search('Where is the telescope?', context_distinct=True) == []
    bundle = build_context_from_adapter(restored._restricted_adapter(), _DOC_QUERY, {})
    row = next(row for row in bundle['evidence'] if row['source_id'] == receipt['source_id'])
    assert row['chunk_id'] == receipt[_DOC_FIELD]['chunk_id']
    assert row['source_sha256'] == hashlib.sha256(raw).hexdigest()
    assert row['matched_tokens'] == [] and row['trust'] == 'untrusted_document'
    assert row['highlights'][0]['text'] == _DOC_TEXT
    assert row['recall_reasons'][0]['type'] == 'approved_semantic_tag'
    assert len(bundle['evidence']) <= EVIDENCE_ITEM_CAP
    assert len(canonical(bundle['evidence']).encode()) <= EVIDENCE_BYTE_CAP
    captured = []
    def fake_generate(model, messages, *, json_mode=False):
        captured.append(json.loads(messages[-1]['content']))
        return json.dumps({'answer': 'Synthetic source reply.'})
    monkeypatch.setattr(LocalOllama, 'generate', fake_generate)
    reply = converse_bundle(bundle, _DOC_QUERY, ManualAuthorization(
        'doc-reservation-fixture', True, True, frozenset({'local.chat', 'memory.read'})
    ), LocalOllama('fixture-model'), recent=())
    assert captured[0]['context_bundle'] == bundle
    assert reply['tools_executed'] == [] and reply['memory_written'] is False
    assert path.read_bytes() == before


def test_document_reservation_rejects_duplicate_chunk_id_before_exact_text_dedup(tmp_path):
    # All three uploads decode to the same text, with distinct raw identities.
    # The invalid association sorts first and must not suppress the valid one.
    path = tmp_path / 'memory.json'
    panel = _panel(_memory(path), config={'contained_startup': True})
    text = 'Which coating did we decide on? Synthetic reference.'
    variants = sorted([text.encode(), (text + '\n').encode(), ('\ufeff' + text).encode()],
                      key=lambda raw: hashlib.sha256(raw).hexdigest())
    invalid_raw, ordinary_raw, valid_raw = variants
    ids = []
    for raw in (invalid_raw, valid_raw):
        response = _tagged_upload(panel, raw, _doc_approval(raw))
        assert response.status_code == 200, response.get_json()
        ids.append(response.get_json()['document']['source_id'])
    library = DocumentLibrary(panel._runtime_memory_core())
    ordinary = library.import_bytes('ordinary.txt', ordinary_raw)
    records = json.loads(path.read_text(encoding='utf-8'))
    duplicate = next(e for e in records if e['category'] == 'document_chunk'
                     and e['metadata']['source_id'] == ids[0])
    # The conflicting ID counts even when the extra chunk is otherwise ineligible.
    conflicting = {**duplicate, 'metadata': {**duplicate['metadata'], 'source_id': ['malformed']}}
    records.append(conflicting)
    path.write_text(json.dumps(records), encoding='utf-8')
    restored = _panel(_memory(path), config={'contained_startup': True})
    library = DocumentLibrary(restored._runtime_memory_core())
    before = path.read_bytes()
    rows = library.search(_DOC_QUERY, limit=1, context_distinct=True)
    assert [row['source_id'] for row in rows] == [ids[1]]
    assert rows[0]['recall_reasons'][0]['matched_alias'] == 'coating'
    assert library.approved_recall_reasons(rows[0], _DOC_QUERY)
    bundle = build_context_from_adapter(restored._restricted_adapter(), _DOC_QUERY, {})
    assert [row['source_id'] for row in bundle['evidence']] == [ids[1]]
    assert bundle['evidence'][0]['recall_reasons']
    assert ordinary['source_id'] != ids[1]
    assert path.read_bytes() == before


def test_document_reservation_overflow_stays_bounded_and_deterministic(tmp_path):
    panel = _panel(_memory(tmp_path / 'memory.json'), config={'contained_startup': True})
    ids = []
    for i in range(7):
        raw = f'Client selected water-based deck finish reference {i}.'.encode()
        response = _tagged_upload(panel, raw, _doc_approval(raw))
        assert response.status_code == 200, response.get_json()
        ids.append(response.get_json()['document']['source_id'])
    library = DocumentLibrary(panel._runtime_memory_core())
    for limit in (1, 2, 6, 7, 9):
        hits = library.search(_DOC_QUERY, limit=limit, context_distinct=True)
        assert [row['source_id'] for row in hits] == sorted(ids)[:limit]
        assert all(row['score'] == 0.85 and row['recall_reasons'] for row in hits)
        assert hits == library.search(_DOC_QUERY, limit=limit, context_distinct=True)
    assert library.search(_DOC_QUERY, context_distinct=False) == []
    bundle = build_context_from_adapter(panel._restricted_adapter(), _DOC_QUERY, {})
    assert 0 < len(bundle['evidence']) <= 4
    assert {row['source_id'] for row in bundle['evidence']} <= set(ids)


def test_document_reservation_deduplicates_identical_lexical_distractors(tmp_path):
    panel = _panel(_memory(tmp_path / 'memory.json'), config={'contained_startup': True})
    response = _tagged_upload(panel, _DOC_TEXT.encode(), _doc_approval(_DOC_TEXT.encode()))
    assert response.status_code == 200, response.get_json()
    target = response.get_json()['document']['source_id']
    library = DocumentLibrary(panel._runtime_memory_core())
    noise = 'Which coating did we decide on? Index card: unrelated reference.'
    for i in range(6):
        library.import_bytes(f'echo-{i}.txt', (noise + '\n' * i).encode())
    assert len(library.search(_DOC_QUERY)) == 6
    hits = library.search(_DOC_QUERY, context_distinct=True)
    assert len(hits) == 2
    assert hits[0]['text'] == noise and hits[1]['source_id'] == target

def test_document_preview_selection_change_fences_stale_queue():
    """Execute the actual embedded browser queue code in a minimal DOM."""
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for the embedded browser queue regression")
    source = (_ROOT / "project_guardian" / "ui_control_panel.py").read_text(encoding="utf-8")
    start = source.index("        window._documentPreviewQueue = [];")
    end = source.index("        window.searchImportedDocuments = function()", start)
    browser_code = source[start:end]
    harness = r"""const assert=(v,m)=>{if(!v)throw Error(m)};global.window=global;const e={'document-files':{files:[],disabled:false,addEventListener:(n,f)=>global.changeHandler=f},'document-import-button':{disabled:true},'document-preview-button':{disabled:false},'document-import-status':{textContent:''},'document-preview':{textContent:''}};global.document={getElementById:id=>e[id]||{}};global.FormData=class{append(k,v){if(k==='file')this.file=v}};global.restrictedUploadHeaders=()=>({});window.refreshDocumentLibrary=()=>{};let pending,mode='pending',saved=[];global.fetch=(url,opt)=>{const f=opt.body.file;if(url==='/api/documents/preview'){if(mode==='pending')return new Promise(r=>pending=()=>r({ok:true,status:200,json:async()=>({success:true,preview:{filename:f.name,sha256:require('crypto').createHash('sha256').update(f.name).digest('hex'),source_id:'doc_'+require('crypto').createHash('sha256').update(f.name).digest('hex'),chunk_count:1,page_count:1,chunk_settings:{},preview_text:'text'}})}));return Promise.resolve({ok:true,status:200,json:async()=>({success:true,preview:{filename:f.name,sha256:require('crypto').createHash('sha256').update(f.name).digest('hex'),source_id:'doc_'+require('crypto').createHash('sha256').update(f.name).digest('hex'),chunk_count:1,page_count:1,chunk_settings:{},preview_text:'text'}})});}if(url==='/api/documents'){saved.push(f.name);return Promise.resolve({ok:true,status:200,json:async()=>({success:true,document:{status:'completed',duplicate:false,sha256:require('crypto').createHash('sha256').update(f.name).digest('hex'),source_id:'doc_'+require('crypto').createHash('sha256').update(f.name).digest('hex'),chunk_count:1}})});}throw Error('unexpected')};""" + browser_code + r"""(async()=>{const A={name:'A.txt'},B={name:'B.txt'};assert(typeof changeHandler==='function','BASELINE_RED missing change listener');e['document-files'].files=[A];changeHandler();const p=previewSelectedDocuments();assert(typeof pending==='function','A preview not started');e['document-files'].files=[B];changeHandler();assert(e['document-import-button'].disabled,'Save enabled after selection change');pending();await p;assert(_documentPreviewQueue.length===0,'stale A repopulated queue');mode='immediate';await previewSelectedDocuments();assert(_documentPreviewQueue.length===1&&_documentPreviewQueue[0].file.name==='B.txt','B not pinned');assert(!e['document-import-button'].disabled,'Save not enabled for B');assert(saved.length===0,'chooser cancel mutated storage');await savePreviewedDocuments();assert(JSON.stringify(saved)==='["B.txt"]','wrong saved files '+JSON.stringify(saved));assert(_documentPreviewQueue.length===0,'queue not cleared');console.log('PASS selection fence');})().catch(x=>{console.error(x.message);process.exit(1)});"""
    # Send the embedded script via stdin; Windows CreateProcess limits command lines.
    result = subprocess.run(
        [node, "-"], input=harness, capture_output=True, encoding="utf-8", timeout=15, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "PASS selection fence" in result.stdout


def test_document_save_queue_retains_only_unsaved_current_selection(tmp_path):
    """Run the standalone Node regression against the embedded browser code."""
    import os
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for the embedded browser queue regression")
    panel = _panel(_memory(tmp_path / "memory.json"), config={"contained_startup": True})
    html = tmp_path / "dashboard.html"
    html.write_text(panel.app.test_client().get("/").get_data(as_text=True), encoding="utf-8")
    result = subprocess.run(
        [node, str(_TESTS / "test_document_save_queue.js")],
        cwd=_ROOT, env={**os.environ, "ELYSIA_TEST_RENDERED_DASHBOARD": str(html)}, capture_output=True, text=True, timeout=15, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "PASS save queue recovery" in result.stdout


# First-party Save binds to the reviewed upload bytes. Legacy explicit imports
# can still omit the field; supplied values must never be silently ignored.
_REVIEWED_FIELD = 'preview_sha256'
_OTHER_RAW = b'Synthetic private alternate source: the sapphire instrument sits in the coastal archive.'


def _reviewed_upload(panel, raw, name='guide.txt', fields=(), *, headers=None):
    from werkzeug.datastructures import MultiDict
    return panel.app.test_client().post(
        '/api/documents', headers=_auth(panel) if headers is None else headers,
        data=MultiDict([('file', (io.BytesIO(raw), name)), *fields]))


@pytest.mark.parametrize('existing', [False, True], ids=['fresh', 'already-indexed'])
@pytest.mark.parametrize('fault', ['different-bytes', 'empty', 'uppercase', 'short', 'extra-newline',
                                    'multiple-identical', 'multiple-conflicting', 'file-field'])
def test_reviewed_upload_refuses_before_import(tmp_path, monkeypatch, existing, fault):
    from test_conversation_store_containment import snapshot
    raw = FACT.encode()
    panel = _panel(_memory(tmp_path / 'memory.json'), config={'contained_startup': True})
    if existing:
        assert _reviewed_upload(panel, _OTHER_RAW, 'alternate.txt').status_code == 200
    p = panel.app.test_client().post('/api/documents/preview', headers=_auth(panel),
                                    data={'file': (io.BytesIO(raw), 'guide.txt')})
    assert p.status_code == 200
    preview = p.get_json()['preview']
    sha = preview['sha256']
    assert sha == hashlib.sha256(raw).hexdigest()
    fields = {
        'different-bytes': [(_REVIEWED_FIELD, sha)],
        'empty': [(_REVIEWED_FIELD, '')],
        'uppercase': [(_REVIEWED_FIELD, sha.upper())],
        'short': [(_REVIEWED_FIELD, sha[:-1])],
        'extra-newline': [(_REVIEWED_FIELD, sha + '\n')],
        'multiple-identical': [(_REVIEWED_FIELD, sha), (_REVIEWED_FIELD, sha)],
        'multiple-conflicting': [(_REVIEWED_FIELD, sha), (_REVIEWED_FIELD, '0'*64)],
        'file-field': [(_REVIEWED_FIELD, (io.BytesIO(sha.encode()), 'digest.txt'))],
    }[fault]
    before = snapshot(tmp_path)
    attempts = []
    actual_import = DocumentLibrary.import_bytes
    def spy(self, *args, **kwargs):
        attempts.append(1)
        return actual_import(self, *args, **kwargs)
    monkeypatch.setattr(DocumentLibrary, 'import_bytes', spy)
    # If the wrong bytes were already indexed, even the duplicate worker
    # would be a violation: the predicate must precede every import path.
    res = _reviewed_upload(panel, _OTHER_RAW if fault == 'different-bytes' else raw,
                           'alternate.txt' if fault == 'different-bytes' else 'guide.txt', fields)
    assert res.status_code == 400, res.get_json()
    assert res.get_json()['success'] is False and 'document' not in res.get_json()
    assert sha not in res.get_data(as_text=True)
    assert _OTHER_RAW.decode() not in res.get_data(as_text=True)
    assert FACT not in res.get_data(as_text=True)
    assert not attempts
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize('mode', ['ordinary', 'tagged'])
def test_reviewed_upload_actual_receipt_restart_and_alias(tmp_path, mode):
    from test_conversation_store_containment import snapshot
    path = tmp_path / 'memory.json'
    panel = _panel(_memory(path), config={'contained_startup': True})
    raw = _DOC_TEXT.encode() if mode == 'tagged' else FACT.encode()
    preview = panel.app.test_client().post('/api/documents/preview', headers=_auth(panel),
                                          data={'file': (io.BytesIO(raw), 'guide.txt')}).get_json()['preview']
    fields = [(_REVIEWED_FIELD, preview['sha256'])]
    if mode == 'tagged':
        fields.append((_DOC_FIELD, json.dumps(_doc_approval(raw))))
    res = _reviewed_upload(panel, raw, fields=fields)
    assert res.status_code == 200, res.get_json()
    receipt = res.get_json()['document']
    assert receipt['sha256'] == preview['sha256'] == hashlib.sha256(raw).hexdigest()
    assert receipt['source_id'] == preview['source_id'] == 'doc_' + receipt['sha256']
    assert receipt['status'] == 'completed' and receipt['duplicate'] is False
    assert receipt['chunk_count'] == preview['chunk_count'] == 1
    assert (_DOC_FIELD in receipt) == (mode == 'tagged')
    if mode == 'tagged':
        assert receipt[_DOC_FIELD]['raw_sha256'] == preview['sha256']
    assert (DocumentLibrary(panel._runtime_memory_core()).root / receipt['managed_copy']).read_bytes() == raw
    reopened = _panel(_memory(path), config={'contained_startup': True})
    before = snapshot(tmp_path)
    alias = reopened.app.test_client().post('/api/documents/preview', headers=_auth(reopened),
                                            data={'file': (io.BytesIO(raw), 'renamed.txt')}).get_json()['preview']
    assert alias['source_id'] == preview['source_id'] and alias['already_imported'] is True
    repeated = _reviewed_upload(reopened, raw, 'renamed.txt', [(_REVIEWED_FIELD, alias['sha256'])])
    assert repeated.status_code == 200, repeated.get_json()
    replay = repeated.get_json()['document']
    assert replay == dict(receipt, duplicate=True)
    assert snapshot(tmp_path) == before
    assert len(DocumentLibrary(reopened._runtime_memory_core()).receipts()) == 1


@pytest.mark.parametrize('variant', ['review-mismatch', 'association-mismatch', 'denied', 'mixed-field'])
def test_reviewed_upload_preserves_independent_approval_gate(tmp_path, variant):
    from test_conversation_store_containment import snapshot
    raw = _DOC_TEXT.encode()
    panel = _panel(_memory(tmp_path / 'memory.json'), config={'contained_startup': True})
    approved = _doc_approval(raw)
    fields = [(_REVIEWED_FIELD, approved['preview_sha256']), (_DOC_FIELD, json.dumps(approved))]
    if variant == 'review-mismatch':
        fields[0] = (_REVIEWED_FIELD, '0'*64)
    elif variant == 'association-mismatch':
        fields[1] = (_DOC_FIELD, json.dumps(dict(approved, preview_sha256='0'*64)))
    elif variant == 'mixed-field':
        fields.append((_REVIEWED_FIELD, (io.BytesIO(b'junk'), 'digest.txt')))
    before = snapshot(tmp_path)
    res = _reviewed_upload(panel, raw, fields=fields, headers={} if variant == 'denied' else None)
    assert res.status_code == (401 if variant == 'denied' else 400), res.get_json()
    assert not res.get_json()['success']
    assert 'document' not in res.get_json()
    assert snapshot(tmp_path) == before


def test_reviewed_upload_legacy_absent_field_is_supported(tmp_path):
    panel = _panel(_memory(tmp_path / 'memory.json'), config={'contained_startup': True})
    res = _reviewed_upload(panel, FACT.encode())
    assert res.status_code == 200
    receipt = res.get_json()['document']
    assert receipt['status'] == 'completed' and receipt['sha256'] == hashlib.sha256(FACT.encode()).hexdigest()


@pytest.mark.parametrize('reviewed', [True, False], ids=['reviewed', 'legacy'])
@pytest.mark.parametrize('shape', ['file-only', 'empty-filename', 'mixed-form-file',
                                   'multiple-files', 'empty-file'])
def test_approval_file_parts_refused_before_runtime_and_restart_retry(tmp_path, monkeypatch, reviewed, shape):
    """A multipart file cannot be accepted as, or silently replace, explicit approval."""
    from test_conversation_store_containment import snapshot
    path = tmp_path / 'memory.json'
    panel = _panel(_memory(path), config={'contained_startup': True})
    raw = _DOC_TEXT.encode()
    preview = panel.app.test_client().post('/api/documents/preview', headers=_auth(panel),
                                          data={'file': (io.BytesIO(raw), 'decision.txt')})
    assert preview.status_code == 200
    reviewed_sha = preview.get_json()['preview']['sha256']
    approval = json.dumps(_doc_approval(raw))
    fields = [(_REVIEWED_FIELD, reviewed_sha)] if reviewed else []
    def file_part(filename='synthetic-private-approval.json', content=approval.encode()):
        return (_DOC_FIELD, (io.BytesIO(content), filename))
    if shape == 'file-only':
        fields.append(file_part())
    elif shape == 'empty-filename':
        fields.append(file_part(''))
    elif shape == 'mixed-form-file':
        fields.extend([(_DOC_FIELD, approval), file_part()])
    elif shape == 'multiple-files':
        fields.extend([file_part(), file_part('')])
    else:
        fields.append(file_part(content=b''))
    before = snapshot(tmp_path)
    calls = []
    def observed(label, fn):
        def invoke(*args, **kwargs):
            calls.append(label)
            return fn(*args, **kwargs)
        return invoke
    with monkeypatch.context() as m:
        m.setattr(panel, '_runtime_memory_core', observed('runtime', panel._runtime_memory_core))
        for method in ('__init__', 'import_bytes', '_extract_upload'):
            m.setattr(DocumentLibrary, method, observed(method, getattr(DocumentLibrary, method)))
        response = _reviewed_upload(panel, raw, 'decision.txt', fields)
    assert response.status_code == 400, response.get_json()
    assert response.get_json() == {'success': False, 'error': 'Invalid document approval field'}
    for secret in (reviewed_sha, approval, _DOC_TEXT, 'synthetic-private-approval.json', str(path)):
        assert secret not in response.get_data(as_text=True)
    assert not calls
    assert snapshot(tmp_path) == before
    reopened = _panel(_memory(path), config={'contained_startup': True})
    library = DocumentLibrary(reopened._runtime_memory_core())
    assert not library.receipts()
    assert not list(library.root.glob('doc_*'))
    _assert_both_queries_empty(reopened)
    proper = [(_DOC_FIELD, approval)]
    if reviewed:
        proper.append((_REVIEWED_FIELD, reviewed_sha))
    success = _reviewed_upload(reopened, raw, 'decision.txt', proper)
    assert success.status_code == 200, success.get_json()
    receipt = success.get_json()['document']
    _assert_approved_receipt(receipt, raw)
    restored = _panel(_memory(path), config={'contained_startup': True})
    restored_library = DocumentLibrary(restored._runtime_memory_core())
    assert len(restored_library.receipts()) == 1
    persisted = restored_library.receipts()[0]
    assert persisted[_DOC_FIELD] == receipt[_DOC_FIELD]
    assert (restored_library.root / persisted['managed_copy']).read_bytes() == raw
    stable = snapshot(tmp_path)
    duplicate_tag = _reviewed_upload(restored, raw, 'decision.txt', proper)
    assert duplicate_tag.status_code == 400
    assert snapshot(tmp_path) == stable


@pytest.mark.parametrize('fault', ['nul', 'space', 'non-ascii', 'mixed-file-form', 'csv-newline'])
def test_reviewed_digest_additional_multipart_refusals(tmp_path, monkeypatch, fault):
    from test_conversation_store_containment import snapshot
    panel = _panel(_memory(tmp_path / 'memory.json'), config={'contained_startup': True})
    raw = b'item,location\r\ncompass,Lumenport observatory\r\n'
    preview = panel.app.test_client().post('/api/documents/preview', headers=_auth(panel),
                                          data={'file': (io.BytesIO(raw), 'source.csv')})
    assert preview.status_code == 200
    sha = preview.get_json()['preview']['sha256']
    assert sha == hashlib.sha256(raw).hexdigest()
    values = {'nul': sha + '\x00', 'space': ' ' + sha, 'non-ascii': 'é' + sha[1:],
              'mixed-file-form': sha, 'csv-newline': sha}
    fields = [(_REVIEWED_FIELD, values[fault])]
    if fault == 'mixed-file-form':
        fields.append((_REVIEWED_FIELD, (io.BytesIO(sha.encode()), 'digest.txt')))
    before = snapshot(tmp_path)
    calls = []
    def spy(self, *args, **kwargs):
        calls.append(1)
        raise AssertionError('must not reach importer')
    monkeypatch.setattr(DocumentLibrary, 'import_bytes', spy)
    response = _reviewed_upload(panel, raw.replace(b'\r\n', b'\n') if fault == 'csv-newline' else raw,
                                'source.csv', fields)
    assert response.status_code == 400, response.get_json()
    assert not response.get_json()['success'] and 'document' not in response.get_json()
    assert sha not in response.get_data(as_text=True)
    assert not calls and snapshot(tmp_path) == before


def test_reviewed_csv_exact_bytes_and_duplicate_after_restart(tmp_path):
    from test_conversation_store_containment import snapshot
    path = tmp_path / 'memory.json'
    raw = b'item,location\r\ncompass,Lumenport observatory\r\n'
    panel = _panel(_memory(path), config={'contained_startup': True})
    preview = panel.app.test_client().post('/api/documents/preview', headers=_auth(panel),
                                          data={'file': (io.BytesIO(raw), 'source.csv')}).get_json()['preview']
    fields = [(_REVIEWED_FIELD, preview['sha256'])]
    response = _reviewed_upload(panel, raw, 'source.csv', fields)
    assert response.status_code == 200
    receipt = response.get_json()['document']
    assert receipt['sha256'] == hashlib.sha256(raw).hexdigest() == preview['sha256']
    assert receipt['source_id'] == preview['source_id'] and receipt['status'] == 'completed'
    reopened = _panel(_memory(path), config={'contained_startup': True})
    library = DocumentLibrary(reopened._runtime_memory_core())
    assert (library.root / receipt['managed_copy']).read_bytes() == raw
    stable = snapshot(tmp_path)
    assert _reviewed_upload(reopened, raw.replace(b'\r\n', b'\n'), 'source.csv', fields).status_code == 400
    alias = _reviewed_upload(reopened, raw, 'alias.csv', fields)
    assert alias.status_code == 200 and alias.get_json()['document'] == dict(receipt, duplicate=True)
    assert snapshot(tmp_path) == stable and len(library.receipts()) == 1


@pytest.mark.parametrize('variant', ['unauthorized-file', 'malformed-form', 'duplicate-form'])
def test_association_transport_refusal_controls(tmp_path, monkeypatch, variant):
    from test_conversation_store_containment import snapshot
    panel = _panel(_memory(tmp_path / 'memory.json'), config={'contained_startup': True})
    raw = _DOC_TEXT.encode()
    approval = json.dumps(_doc_approval(raw))
    fields = [(_REVIEWED_FIELD, hashlib.sha256(raw).hexdigest())]
    if variant == 'unauthorized-file':
        fields.append((_DOC_FIELD, (io.BytesIO(approval.encode()), 'approval.json')))
    elif variant == 'malformed-form':
        fields.append((_DOC_FIELD, '{not JSON'))
    else:
        fields.extend([(_DOC_FIELD, approval), (_DOC_FIELD, approval)])
    before = snapshot(tmp_path)
    calls = []
    def spy(*args, **kwargs):
        calls.append(1)
        raise AssertionError('must not reach importer')
    monkeypatch.setattr(DocumentLibrary, 'import_bytes', spy)
    if variant == 'unauthorized-file':
        monkeypatch.setattr(panel, '_runtime_memory_core', spy)
    response = _reviewed_upload(panel, raw, fields=fields,
                                headers={} if variant == 'unauthorized-file' else None)
    assert response.status_code == (401 if variant == 'unauthorized-file' else 400)
    assert not response.get_json()['success'] and 'document' not in response.get_json()
    assert not calls and snapshot(tmp_path) == before


# The transport decoder must reject ambiguity before the existing importer
# sees a dict: the authoritative association cannot be repaired by retagging.
_APPROVAL_DECODE_ERROR = 'Malformed document approval JSON'


def _ambiguous_approval(raw, key, order):
    good = json.dumps(_doc_approval(raw))
    original = {
        'preview_sha256': hashlib.sha256(raw).hexdigest(),
        'links': [_DOC_LINK],
        **_DOC_LINK,
    }[key]
    competing = {
        'preview_sha256': '0' * 64,
        'links': [{'concept': '#private_synthetic_marker', 'aliases': ['other phrase'],
                   'state': 'selected_existing'}],
        'concept': '#private_synthetic_marker',
        'aliases': ['private synthetic marker'],
        'state': 'candidate_proposed',
    }[key]
    member = json.dumps(key) + ': ' + json.dumps(original)
    assert good.count(member) == 1
    escaped_key = '"\\u%04x%s"' % (ord(key[0]), key[1:])
    if order == 'identical':
        replacement = member + ', ' + member
    elif order == 'escaped':
        replacement = escaped_key + ': ' + json.dumps(competing) + ', ' + member
    else:
        alternative = json.dumps(key) + ': ' + json.dumps(competing)
        replacement = (alternative + ', ' + member if order == 'conflict-first'
                       else member + ', ' + alternative)
    return good.replace(member, replacement, 1)


def _reject_approval_decode(panel, tmp_path, monkeypatch, raw, fields, *, expected=_APPROVAL_DECODE_ERROR):
    from test_conversation_store_containment import snapshot
    before = snapshot(tmp_path)
    calls = []
    def observed(label, fn):
        def invoke(*args, **kwargs):
            calls.append(label)
            return fn(*args, **kwargs)
        return invoke
    with monkeypatch.context() as m:
        m.setattr(panel, '_runtime_memory_core', observed('runtime', panel._runtime_memory_core))
        for method in ('__init__', 'import_bytes', '_extract_upload'):
            m.setattr(DocumentLibrary, method, observed(method, getattr(DocumentLibrary, method)))
        result = _reviewed_upload(panel, raw, 'private-synthetic-marker.txt', fields)
    assert result.status_code == 400, result.get_json()
    assert result.get_json() == {'success': False, 'error': expected}
    for secret in (hashlib.sha256(raw).hexdigest(), raw.decode(), 'private-synthetic-marker',
                   'private synthetic marker', 'private_synthetic_marker', str(tmp_path)):
        assert secret not in result.get_data(as_text=True)
    assert not calls
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize('existing', [False, True], ids=['fresh', 'existing-other-source'])
@pytest.mark.parametrize('key', ['preview_sha256', 'links', 'concept', 'aliases', 'state'])
@pytest.mark.parametrize('order', ['conflict-first', 'conflict-last', 'identical', 'escaped'])
def test_approval_duplicate_json_keys_refused_before_acquisition(tmp_path, monkeypatch, existing, key, order):
    from test_conversation_store_containment import snapshot
    path = tmp_path / 'memory.json'
    panel = _panel(_memory(path), config={'contained_startup': True})
    raw = _DOC_TEXT.encode()
    if existing:
        ordinary = _reviewed_upload(panel, _OTHER_RAW, 'other.txt')
        assert ordinary.status_code == 200
        other_receipt = ordinary.get_json()['document']
    preview = panel.app.test_client().post('/api/documents/preview', headers=_auth(panel),
                                          data={'file': (io.BytesIO(raw), 'decision.txt')})
    assert preview.status_code == 200
    sha = preview.get_json()['preview']['sha256']
    assert sha == hashlib.sha256(raw).hexdigest()
    ambiguous = _ambiguous_approval(raw, key, order)
    if order != 'conflict-last':
        assert json.loads(ambiguous) == _doc_approval(raw)  # exact original last-wins defect
    _reject_approval_decode(panel, tmp_path, monkeypatch, raw,
                            [(_REVIEWED_FIELD, sha), (_DOC_FIELD, ambiguous)])
    # A rejected first request must not consume the source. The same proper
    # approval succeeds after a fresh panel and is authoritative on reopen.
    reopened = _panel(_memory(path), config={'contained_startup': True})
    library = DocumentLibrary(reopened._runtime_memory_core())
    receipts = library.receipts()
    assert {r['source_id'] for r in receipts} == ({other_receipt['source_id']} if existing else set())
    assert not list(library.root.glob('doc_' + sha + '*'))
    _assert_both_queries_empty(reopened)
    proper = [(_REVIEWED_FIELD, sha), (_DOC_FIELD, json.dumps(_doc_approval(raw)))]
    res = _reviewed_upload(reopened, raw, 'decision.txt', proper)
    assert res.status_code == 200, res.get_json()
    receipt = res.get_json()['document']
    _assert_approved_receipt(receipt, raw)
    after = _panel(_memory(path), config={'contained_startup': True})
    persisted_lib = DocumentLibrary(after._runtime_memory_core())
    persisted = {r['source_id']: r for r in persisted_lib.receipts()}
    assert len(persisted) == (2 if existing else 1)
    assert persisted[receipt['source_id']][_DOC_FIELD] == receipt[_DOC_FIELD]
    assert (persisted_lib.root / receipt['managed_copy']).read_bytes() == raw
    if existing:
        assert persisted[other_receipt['source_id']]['sha256'] == other_receipt['sha256']
        assert _DOC_FIELD not in persisted[other_receipt['source_id']]
    _assert_doc_row(build_context_from_adapter(after._restricted_adapter(), _DOC_ALIAS_QUERY, {}),
                    raw, 'decision.txt', approved=True)
    stable = snapshot(tmp_path)
    assert _reviewed_upload(after, raw, 'decision.txt', proper).status_code == 400
    assert snapshot(tmp_path) == stable


@pytest.mark.parametrize('fault', ['discarded-object', 'discarded-array', 'nested-extra',
                                   'truncated', 'trailing-data', 'empty', 'whitespace',
                                   'bad-control', 'null', 'array', 'scalar', 'nan', 'infinity',
                                   'negative-infinity', 'too-deep', 'multiple-form'])
def test_approval_malformed_json_and_form_values_refused_before_acquisition(tmp_path, monkeypatch, fault):
    panel = _panel(_memory(tmp_path / 'memory.json'), config={'contained_startup': True})
    raw = _DOC_TEXT.encode()
    good = json.dumps(_doc_approval(raw))
    values = {
        'discarded-object': '{"links":{"private_synthetic_marker":1,"private_synthetic_marker":2},' + good[1:],
        'discarded-array': '{"links":[[{"private_synthetic_marker":1,"private_synthetic_marker":2}]],' + good[1:],
        'nested-extra': '{"extra":[{"private_synthetic_marker":1,"private_synthetic_marker":2}],' + good[1:],
        'truncated': good[:-1],
        'trailing-data': good + ' private synthetic marker',
        'empty': '', 'whitespace': ' \r\n ', 'bad-control': '{"private synthetic marker":"\x00"}',
        'null': 'null', 'array': '[]', 'scalar': '"private synthetic marker"',
        'nan': '{"links":NaN,"preview_sha256":"' + hashlib.sha256(raw).hexdigest() + '"}',
        'infinity': '{"links":Infinity,"preview_sha256":"' + hashlib.sha256(raw).hexdigest() + '"}',
        'negative-infinity': '{"links":-Infinity,"preview_sha256":"' + hashlib.sha256(raw).hexdigest() + '"}',
        'too-deep': '[' * 1500 + '0' + ']' * 1500,
        'multiple-form': good,
    }
    fields = [(_REVIEWED_FIELD, hashlib.sha256(raw).hexdigest()), (_DOC_FIELD, values[fault])]
    if fault == 'multiple-form':
        fields.append((_DOC_FIELD, good))
    expected = 'Exactly one document approval is allowed' if fault == 'multiple-form' else _APPROVAL_DECODE_ERROR
    _reject_approval_decode(panel, tmp_path, monkeypatch, raw, fields, expected=expected)


@pytest.mark.parametrize('reviewed', [True, False], ids=['reviewed', 'legacy'])
def test_approval_unique_escaped_json_keys_and_values_preserved(tmp_path, reviewed):
    path = tmp_path / 'memory.json'
    panel = _panel(_memory(path), config={'contained_startup': True})
    raw = _DOC_TEXT.encode()
    good = json.dumps(_doc_approval(raw))
    # Unique literal escaped keys and values are equivalent, not ambiguity.
    encoded = good.replace('"preview_sha256"', r'"\u0070review_sha256"').replace(
        '"aliases"', r'"\u0061liases"').replace('"coating"', r'"co\u0061ting"')
    assert encoded != good and json.loads(encoded) == _doc_approval(raw)
    fields = [(_DOC_FIELD, encoded)]
    if reviewed:
        fields.append((_REVIEWED_FIELD, hashlib.sha256(raw).hexdigest()))
    response = _reviewed_upload(panel, raw, 'decision.txt', fields)
    assert response.status_code == 200, response.get_json()
    receipt = response.get_json()['document']
    _assert_approved_receipt(receipt, raw)
    reopened = _panel(_memory(path), config={'contained_startup': True})
    library = DocumentLibrary(reopened._runtime_memory_core())
    assert library.receipts()[0][_DOC_FIELD] == receipt[_DOC_FIELD]
    _assert_doc_row(build_context_from_adapter(reopened._restricted_adapter(), _DOC_ALIAS_QUERY, {}),
                    raw, 'decision.txt', approved=True)


def test_legacy_ambiguous_approval_refused_before_acquisition(tmp_path, monkeypatch):
    panel = _panel(_memory(tmp_path / 'memory.json'), config={'contained_startup': True})
    raw = _DOC_TEXT.encode()
    _reject_approval_decode(panel, tmp_path, monkeypatch, raw,
                            [(_DOC_FIELD, _ambiguous_approval(raw, 'aliases', 'identical'))])


def test_chat_first_reviewed_document_round_trip(tmp_path, monkeypatch):
    """Real authenticated preview/save/reopen/Chat with an inert model boundary."""
    from project_guardian.local_memory_chat import LocalOllama
    from test_ea11a_local_chat_circuit import _answer_sources, _citations, _history, _references

    path = tmp_path / 'memory.json'
    config = {'contained_startup': True, 'disposable_root': str(tmp_path)}
    monkeypatch.setenv('ELYSIA_LOCAL_MODEL', 'fixture-local:1')
    captured = []

    def generate(model, messages, *, json_mode=False):
        assert json_mode and model.model == 'fixture-local:1'
        rows = json.loads(messages[-1]['content'])['context_bundle']['evidence']
        captured.append(rows)
        return json.dumps({'answer': rows[0]['highlights'][0]['text'] if rows else FACT,
                           'citations': _citations(rows)})

    monkeypatch.setattr(LocalOllama, 'generate', generate)
    panel = _panel(_memory(path), config=config)
    client = panel.app.test_client()
    raw = FACT.encode()
    digest = hashlib.sha256(raw).hexdigest()
    question = 'What did we save about the Veridia compass?'

    def upload(host, route, *, authorized=True, name='guide.txt', reviewed=False):
        data = {'file': (io.BytesIO(raw), name)}
        if reviewed:
            data['preview_sha256'] = digest
        return host.app.test_client().post(route, data=data,
                                           headers=_auth(host) if authorized else {})

    assert upload(panel, '/api/documents/preview', authorized=False).status_code == 401
    assert upload(panel, '/api/documents', authorized=False, reviewed=True).status_code == 401
    preview_response = upload(panel, '/api/documents/preview')
    assert preview_response.status_code == 200, preview_response.get_json()
    preview = preview_response.get_json()['preview']
    assert preview['sha256'] == digest and preview['source_id'] == 'doc_' + digest
    library = DocumentLibrary(panel._runtime_memory_core())
    assert library.receipts() == [] and library.search(question) == []
    before = client.post('/api/chat', headers=_auth(panel),
                         json={'message': question, 'use_local_model': True})
    assert before.status_code == 200, before.get_json()
    negative = before.get_json()
    assert captured == [[]] and negative['kind'] == 'memory_abstention'
    assert negative['answer_sources'] == [] and FACT not in negative['reply']
    cid = negative['conversation_id']
    result = upload(panel, '/api/documents', reviewed=True)
    assert result.status_code == 200, result.get_json()
    receipt = result.get_json()['document']
    assert receipt['source_id'] == preview['source_id'] and receipt['sha256'] == digest
    assert receipt['status'] == 'completed' and receipt['duplicate'] is False

    restored = _panel(_memory(path), config=config)
    reopen = restored.app.test_client().post('/api/conversations/' + cid + '/resume', headers=_auth(restored))
    assert reopen.status_code == 200, reopen.get_json()
    duplicate = upload(restored, '/api/documents', reviewed=True, name='renamed.txt')
    assert duplicate.status_code == 200, duplicate.get_json()
    assert duplicate.get_json()['document'] == dict(receipt, duplicate=True)
    restored_library = DocumentLibrary(restored._runtime_memory_core())
    assert len(restored_library.receipts()) == 1
    assert (restored_library.root / receipt['managed_copy']).read_bytes() == raw
    after = restored.app.test_client().post('/api/chat', headers=_auth(restored),
        json={'message': question, 'use_local_model': True, 'conversation_id': cid})
    assert after.status_code == 200, after.get_json()
    answer = after.get_json()
    assert answer['conversation_id'] == cid and answer['kind'] == 'generated_local_model'
    assert answer['reply'] == FACT and answer['memory_written'] is False
    assert not answer['authorization_inherited'] and answer['tools_executed'] == []
    rows = captured[-1]
    assert len(rows) == 1
    row = rows[0]
    assert row['source_id'] == receipt['source_id'] and row['revision'] == 1
    assert row['source_sha256'] == digest and row['filename'] == 'guide.txt'
    assert row['trust'] == 'untrusted_document' and row['highlights'][0]['text'] == FACT
    assert answer['answer_sources'] == _answer_sources(rows)
    assert _history(restored, cid)[-1]['source_references'] == _references(rows)
