"""Explicit approved document recall: actual persisted receipts and rendered lookup."""
import io
import json
import re
import shutil
import subprocess

import pytest

from test_control_panel_restricted_runtime import _auth, _memory, _panel
from project_guardian import document_ingestion, local_documents_search
from project_guardian.document_ingestion import DocumentLibrary
from project_guardian.local_memory_chat import (
    LOCAL_MODEL_ENV, LocalOllama, build_context_from_adapter,
)

FIELD = 'approved_document_association_v1'
LINK = {'concept': '#finish_choice', 'aliases': ['coating', 'surface coating'], 'state': 'selected_existing'}
ROTATE_LINK = {'concept': '#protective_layer', 'aliases': ['surface sealant'], 'state': 'selected_existing'}
MODE = {'approved_associations': True}
QUERY = 'Which coating did we decide on?'
RAW = b'Client selected water-based deck finish.'

SCOPE_QUERIES = (
    'Which coating for project Larkspur and Moonbeam?',
    'Which coating for projects Larkspur and Moonbeam?',
    'Which coating for PROJECTS Larkspur and Moonbeam?',
    'Which coating for the projects Larkspur and Moonbeam?',
    'Which coating across projects Larkspur and unknown?',
    'Which coating across projects?',
    'Which coating for projects-Larkspur?',
    'Which coating for projects’ Larkspur?',
)


def panel_for(path):
    return _panel(_memory(path), config={'contained_startup': True, 'disposable_root': str(path.parent)})


def upload(panel, name, raw, links=None):
    client, auth = panel.app.test_client(), _auth(panel)
    preview = client.post('/api/documents/preview', headers=auth, data={'file': (io.BytesIO(raw), name)})
    assert preview.status_code == 200, preview.get_json()
    p = preview.get_json()['preview']
    data = {'file': (io.BytesIO(raw), name), 'preview_sha256': p['sha256']}
    if links is not None:
        data[FIELD] = json.dumps({'preview_sha256': p['sha256'], 'links': links})
    saved = client.post('/api/documents', headers=auth, data=data)
    assert saved.status_code == 200, saved.get_json()
    row = saved.get_json()['document']
    assert row['source_id'] == p['source_id'] and row['status'] == 'completed'
    return row


def search(panel, query=QUERY, mode=MODE, status=200, headers=None):
    response = panel.app.test_client().post('/api/documents/search',
        headers=_auth(panel) if headers is None else headers, json={'query': query, **mode})
    assert response.status_code == status, response.get_json()
    return {'status': status, 'body': response.get_json()}


def matches(panel, query=QUERY, mode=MODE):
    result = search(panel, query, mode)['body']
    assert result['success'] is True and result['complete'] is True
    return result['matches']


def approved_match(row, receipt, raw):
    assert row['source_id'] == receipt['source_id']
    assert row['chunk_id'] == receipt[FIELD]['chunk_id']
    assert row['content_sha256'] == receipt[FIELD]['content_sha256']
    assert row['filename'] == receipt['filename'] and row['page'] == 1
    assert row['text'] == raw.decode() and row['trust'] == 'untrusted_document'
    assert row['recall_reason'] == 'approved_association'
    assert 'recall_reasons' not in row and FIELD not in row and 'project_id' not in row


def test_actual_approved_document_no_model_recall(tmp_path, monkeypatch):
    monkeypatch.delenv(LOCAL_MODEL_ENV, raising=False)
    path = tmp_path / 'memory.json'
    panel = panel_for(path)
    target = upload(panel, 'decision.txt', RAW, [LINK, ROTATE_LINK])
    # Independently admitted unapproved source with similar extract text.
    other = upload(panel, 'other.txt', b'Client selected water-based deck finish for a different railing.')
    infer = upload(panel, 'inferred.txt', b'Owner selected water-based deck finish for the railing.')
    before = path.read_bytes()
    library = DocumentLibrary(panel._runtime_memory_core())
    assert library.search(QUERY) == []
    # Existing model-context selection can already recover the approved phrase;
    # its inferred vocabulary, score uplift and reason shape must stay unchanged.
    model_before = library.search(QUERY, context_distinct=True)
    bundle_before = build_context_from_adapter(panel._restricted_adapter(), QUERY, {})['evidence']
    cited = next(r for r in bundle_before if r['source_id'] == target['source_id'])
    assert cited['recall_reasons'][0]['matched_alias'] == 'coating'
    assert cited['chunk_id'] == target[FIELD]['chunk_id']
    model_target = next(r for r in model_before if r['source_id'] == target['source_id'])
    assert model_target['score'] == 0.85 and model_target['recall_reasons'][0]['matched_alias'] == 'coating'
    assert {other['source_id'], infer['source_id']} <= {r['source_id'] for r in model_before}
    assert path.read_bytes() == before
    forbidden = []
    def block(*args, **kwargs):
        forbidden.append(True)
        pytest.fail('explicit lookup must not call model, transport, folder or conversation')
    monkeypatch.setattr(LocalOllama, '_request', block)
    monkeypatch.setattr(LocalOllama, 'generate', block)
    monkeypatch.setattr(local_documents_search, 'search_local_documents', block)
    panel.orchestrator.ask_ai = block
    monkeypatch.setattr(panel, '_conversation_store', block)
    for mode in ({}, {'approved_associations': False}, {'approved_associations': 'true'},
                 {'approved_associations': 1}, {'approved_associations': None}):
        assert matches(panel, QUERY, mode) == []
    # This fails at BASE: no explicit deterministic approval search exists.
    row, = matches(panel)
    approved_match(row, target, RAW)
    assert row['score'] == 0
    assert matches(panel, 'Which coatings?') == []
    # Complete approved alias rotation; qualifiers must not be discarded.
    row, = matches(panel, 'What is the sealant of the surface?')
    approved_match(row, target, RAW)
    assert matches(panel, 'surface sealant') == [row]
    assert matches(panel, 'What is the extra sealant of the surface?') == []
    assert matches(panel, 'surface sealants') == []
    for scoped in ('Which coatings for project Larkspur?', 'Which coating for project Larkspur?',
                   'Which coating for project Larkspur and another?', 'Which coating project Larkspur'):
        rows = matches(panel, scoped)
        assert target['source_id'] not in {r['source_id'] for r in rows}
        assert all('recall_reason' not in r for r in rows)
        assert [r['source_id'] for r in rows] == [r['source_id'] for r in matches(panel, scoped, {})]
    lexical = matches(panel, 'deck finish', {})
    assert len(lexical) == 3
    assert {r['source_id'] for r in matches(panel, 'deck finish')} == {r['source_id'] for r in lexical}
    assert all('recall_reason' not in r for r in matches(panel, 'deck finish for project Larkspur'))
    # Reopen and exercise read-only route and ordinary model-context parity.
    panel = panel_for(path)
    panel.orchestrator.ask_ai = block
    monkeypatch.setattr(panel, '_conversation_store', block)
    approved_match(matches(panel)[0], target, RAW)
    assert DocumentLibrary(panel._runtime_memory_core()).search(QUERY, context_distinct=True) == model_before
    assert build_context_from_adapter(panel._restricted_adapter(), QUERY, {})['evidence'] == bundle_before
    denied = search(panel, headers={}, status=401)
    remote = panel.app.test_client().post('/api/documents/search', headers=_auth(panel),
        json={'query': QUERY, **MODE}, environ_overrides={'REMOTE_ADDR': '192.0.2.5'})
    assert remote.status_code == 403
    for invalid in ([], ['query'], 'query', {'query': False}, {'query': ' '}):
        assert panel.app.test_client().post('/api/documents/search',
            headers=_auth(panel), json=invalid).status_code == 400
    assert (DocumentLibrary(panel._runtime_memory_core()).root / target['managed_copy']).read_bytes() == RAW
    assert not forbidden
    assert path.read_bytes() == before

    # The actual rendered handlers send different request modes, consume
    # actual authenticated response snapshots, and never display raw metadata.
    node = shutil.which('node')
    if not node:
        pytest.skip('Node required for rendered explicit lookup')
    html = panel.app.test_client().get('/').get_data(as_text=True)
    script = re.search(r'<script>(.*?)</script>', html, re.S).group(1).replace(
        panel._dashboard_operator_token(), 'synthetic-token-only')
    responses = {
        'approved': search(panel), 'legacy': search(panel, mode={}),
        'scope': search(panel, 'deck finish for project Larkspur'),
        'denied': denied,
    }
    assert not forbidden and path.read_bytes() == before
    # Add genuine independently imported lexical matches (including a
    # receipt-approved literal match) after the previous response snapshots.
    scoped_approved = upload(panel, 'approved-literal.txt', b'Coating reference for a project.', [LINK])
    scoped_ordinary = upload(panel, 'ordinary-literal.txt', b'Coating projects reference for Larkspur and Moonbeam.')
    scope_before = path.read_bytes()
    scope_snapshots = []
    for query in SCOPE_QUERIES:
        chat_response = search(panel, query)
        library_response = search(panel, query, {})
        for response in (chat_response, library_response):
            assert response['body']['complete'] is True
            ids = {row['source_id'] for row in response['body']['matches']}
            assert {scoped_approved['source_id'], scoped_ordinary['source_id']} <= ids
            assert target['source_id'] not in ids
            assert all('recall_reason' not in row for row in response['body']['matches'])
        keys = ('source_id', 'chunk_id', 'filename', 'page', 'text', 'score')
        assert [tuple(row[k] for k in keys) for row in chat_response['body']['matches']] == [
            tuple(row[k] for k in keys) for row in library_response['body']['matches']]
        scope_snapshots.append({'query': query, 'chat': chat_response, 'library': library_response})
    assert not forbidden and path.read_bytes() == scope_before
    harness = r"""
const assert=require('node:assert/strict'),vm=require('node:vm'),f=JSON.parse(require('node:fs').readFileSync(0,'utf8'));
const calls=[];
const fields=new Map();
function field(id){if(!fields.has(id))fields.set(id,{value:'',textContent:'',checked:false,hidden:false,
    style:{},classList:{add(){},remove(){},contains(){return false;}},addEventListener(){},setAttribute(){},
    removeAttribute(){},appendChild(){},get children(){return [];},set innerHTML(v){throw Error('unsafe HTML');}});
    return fields.get(id);}
const window={location:{href:'http://localhost/'}};
const c={window,document:{body:{setAttribute(){}},getElementById:field,createElement:()=>field('created'),
    querySelectorAll:()=>[],addEventListener(){}},console:{log(){},error(){}},
    localStorage:{getItem:()=>null},setInterval(){},setTimeout(){},
    fetch(url,opts){assert.equal(url,'/api/documents/search');
        return new Promise(resolve=>calls.push({opts,respond(status,body){resolve({status,ok:status===200,json:async()=>body});}}));}};
vm.runInNewContext(f.script,c);
const msg=field('api-chat-message'),out=field('chat-saved-document-results'),prior=field('api-chat-result');
const lib=field('document-query'),libOut=field('document-search-results');
prior.textContent='prior receipt';field('conversation-select').value='';
window._activeConversationId='';
function take(query,approved){
    const x=calls.shift();assert.ok(x);
    assert.deepEqual(JSON.parse(x.opts.body),approved?{query,approved_associations:true}:{query});
    assert.equal(x.opts.headers['X-Elysia-Token'],'synthetic-token-only');return x;
}
async function chat(query,response){
    msg.value=query;const p=window.searchSavedDocumentsFromChat();
    take(query,true).respond(response.status,response.body);await p;
}
(async()=>{
    await chat(f.query,f.responses.approved);
    assert.match(out.textContent,/Recall: operator-approved association/);
    assert.match(out.textContent,/untrusted document/);
    assert.match(out.textContent,/unscoped/);
    assert.ok(out.textContent.includes(f.target.source_id));
    assert.ok(out.textContent.includes(f.target.chunk_id));
    assert.ok(out.textContent.includes(f.target.text));
    assert.equal(prior.textContent,'prior receipt');assert.equal(msg.value,f.query);
    lib.value=f.query;const p=window.searchImportedDocuments();
    take(f.query,false).respond(200,f.responses.legacy.body);await p;
    assert.match(libOut.textContent,/No verified document matches/);
    assert.doesNotMatch(libOut.textContent,/Recall: operator-approved association/);
    await chat('deck finish for project Larkspur',f.responses.scope);
    assert.match(out.textContent,/unscoped/);assert.doesNotMatch(out.textContent,/Recall: operator-approved association/);
    for(const scope of f.scopeSnapshots){
        await chat(scope.query,scope.chat);
        lib.value=scope.query;const pending=window.searchImportedDocuments();
        take(scope.query,false).respond(scope.library.status,scope.library.body);await pending;
        for(const [element,response] of [[out,scope.chat],[libOut,scope.library]]){
            assert.match(element.textContent,/unscoped/);
            assert.doesNotMatch(element.textContent,/Recall: operator-approved association|invalid or ambiguous/);
            assert.ok(!element.textContent.includes(f.target.source_id));
            for(const row of response.body.matches){
                assert.ok(element.textContent.includes(row.source_id));
                assert.ok(element.textContent.includes(row.chunk_id));
                assert.ok(element.textContent.includes(row.filename));
                assert.ok(element.textContent.includes('page/location '+row.page));
                assert.ok(element.textContent.includes(row.text));
            }
        }
        assert.equal(prior.textContent,'prior receipt');assert.equal(msg.value,scope.query);
    }
    for(const mutate of [
        r=>r.recall_reason='private reason',r=>r.recall_reason=true,
        r=>r.recall_reason=null,r=>r.page=2,r=>r.filename='item.md',
        r=>{r.chunk_number=1;r.chunk_id=r.source_id+':document-v1:1';},
        r=>{r.start=1;r.end+=1;},
    ]){
        const d=structuredClone(f.responses.approved);mutate(d.body.matches[0]);
        await chat(f.query,d);assert.match(out.textContent,/invalid or ambiguous/);
        assert.doesNotMatch(out.textContent,/private reason|Recall: operator-approved association/);
        assert.ok(!out.textContent.includes(f.target.text));
    }
    const supplied=structuredClone(f.responses.approved);
    delete supplied.body.matches[0].recall_reason;
    supplied.body.matches[0].recall_reasons=[{type:'approved_semantic_tag',actor:'PRIVATE_META'}];
    await chat(f.query,supplied);
    assert.doesNotMatch(out.textContent,/Recall: operator-approved association|PRIVATE_META/);
    await chat(f.query,f.responses.denied);assert.match(out.textContent,/authentication denied/);
    assert.equal(prior.textContent,'prior receipt');assert.equal(calls.length,0);
})().catch(e=>{process.stderr.write(String(e.stack));process.exitCode=1;});
"""
    rendered = subprocess.run([node, '-e', harness], input=json.dumps({
        'script': script, 'query': QUERY, 'responses': responses,
        'target': responses['approved']['body']['matches'][0],
        'scopeSnapshots': scope_snapshots,
    }), text=True, encoding='utf-8', capture_output=True, timeout=30)
    assert rendered.returncode == 0, rendered.stderr
    assert not forbidden and path.read_bytes() == scope_before


@pytest.mark.parametrize('query', SCOPE_QUERIES)
def test_explicit_project_cues_preserve_literal_document_results(tmp_path, query):
    path = tmp_path / 'memory.json'
    panel = panel_for(path)
    alias_only = upload(panel, 'topic.txt', RAW, [LINK])
    approved_literal = upload(panel, 'approved-literal.txt',
                              b'Coating reference for a project.', [LINK])
    ordinary_literal = upload(panel, 'ordinary-literal.txt',
                              b'Coating projects reference for Larkspur and Moonbeam.')
    library = DocumentLibrary(panel._runtime_memory_core())
    before = path.read_bytes()
    originals = {r['source_id']: (library.root / r['managed_copy']).read_bytes()
                 for r in (alias_only, approved_literal, ordinary_literal)}
    default = matches(panel, query, {})
    recalled = matches(panel, query)
    keys = ('source_id', 'chunk_id', 'filename', 'page', 'text', 'score')
    def identity(rows):
        return [tuple(row[k] for k in keys) for row in rows]
    assert {row['source_id'] for row in default} == {
        approved_literal['source_id'], ordinary_literal['source_id']}
    # Preserve both lexical identities, including an approved receipt whose
    # passage itself matches. Never add or mark a topical alias on scope cues.
    assert identity(recalled) == identity(default)
    assert all('recall_reason' not in row for row in recalled)
    # An unrelated word containing "project" must not disable actual recall.
    for control in ('Which coating for projectors?', 'Which coating for projections?'):
        hits = matches(panel, control)
        row = next(r for r in hits if r['source_id'] == alias_only['source_id'])
        approved_match(row, alias_only, RAW)
        assert row['score'] == 0
    assert path.read_bytes() == before
    for receipt in (alias_only, approved_literal, ordinary_literal):
        assert (library.root / receipt['managed_copy']).read_bytes() == originals[receipt['source_id']]


def test_approved_document_recall_mixed_limit_and_partial(tmp_path, monkeypatch):
    path = tmp_path / 'memory.json'
    panel = panel_for(path)
    approved = [
        upload(panel, f'approved-{i}.txt', f'Client selected water-based deck finish entry {i}.'.encode(), [LINK, ROTATE_LINK])
        for i in range(2)
    ]
    distractors = [
        upload(panel, f'lexical-{i}.txt', f'Which coating did we decide on? Unrelated index {i}.'.encode())
        for i in range(6)
    ]
    before = path.read_bytes()
    legacy = matches(panel, mode={})
    assert len(legacy) == 6
    assert {r['source_id'] for r in legacy} == {r['source_id'] for r in distractors}
    new = matches(panel)
    assert len(new) == 6 and new[:-1] == [{k: v for k, v in r.items() if k in new[0]} for r in legacy[:5]]
    target = min(r['source_id'] for r in approved)
    assert new[-1]['source_id'] == target and new[-1]['score'] == 0
    assert new[-1]['recall_reason'] == 'approved_association'
    assert matches(panel) == new
    lib = DocumentLibrary(panel._runtime_memory_core())
    assert lib.search(QUERY, limit=1, approved_associations=True) == [new[-1]]
    assert lib.search(QUERY, limit=0, approved_associations=True) == []
    with monkeypatch.context() as m:
        m.setattr(document_ingestion, 'SEARCH_MAX_SOURCE_ATTEMPTS', 1)
        partial = search(panel)['body']
        assert partial['complete'] is False and partial['matches'] == [new[0]]
        # Alias-only approved results use exactly the same bounded verification
        # and preserve the marker only on verified partials.
        alias_partial = search(panel, 'surface sealant')['body']
        assert alias_partial['complete'] is False and len(alias_partial['matches']) == 1
        assert alias_partial['matches'][0]['source_id'] == target
        assert alias_partial['matches'][0]['score'] == 0
        assert alias_partial['matches'][0]['recall_reason'] == 'approved_association'
    with monkeypatch.context() as m:
        m.setattr(document_ingestion, 'SEARCH_VERIFY_BUDGET_SEC', 0)
        zero = search(panel)['body']
        assert zero['complete'] is False and zero['matches'] == []
    assert path.read_bytes() == before


@pytest.mark.parametrize('mutation', ['receipt', 'duplicate', 'forged_chunk', 'missing', 'corrupt', 'stale'])
def test_approved_document_recall_integrity(tmp_path, monkeypatch, mutation):
    path = tmp_path / 'memory.json'
    panel = panel_for(path)
    target = upload(panel, 'decision.txt', RAW, [LINK])
    library = DocumentLibrary(panel._runtime_memory_core())
    original = library.root / target['managed_copy']
    initial = path.read_bytes()
    records = json.loads(initial)
    chunk = next(e for e in records if e['category'] == 'document_chunk')
    receipt = next(e['metadata'] for e in records if e['category'] == 'document_source'
                   and e['metadata']['status'] == 'completed')
    if mutation == 'receipt':
        receipt[FIELD]['approving_actor'] = 'not-approved'
    elif mutation == 'duplicate':
        records.append({**chunk, 'metadata': {**chunk['metadata'], 'source_id': ['malformed']}})
    elif mutation == 'forged_chunk':
        receipt.pop(FIELD)
        chunk['metadata'].update(recall_reason='approved_association',
            recall_reasons=[{'type': 'approved_semantic_tag'}], related_terms=['coating'])
    elif mutation == 'missing':
        original.unlink()
    elif mutation == 'corrupt':
        original.write_bytes(b'corrupt synthetic original')
    if mutation in ('receipt', 'duplicate', 'forged_chunk'):
        path.write_text(json.dumps(records), encoding='utf-8')
    panel = panel_for(path)
    if mutation == 'stale':
        # Change only the synthetic primary after source verification and
        # before final freshness checks; never certify that old snapshot.
        verify = DocumentLibrary._verify_search_source
        def stale(self, *a, **kw):
            result = verify(self, *a, **kw)
            path.write_bytes(initial + b'\n')
            return result
        monkeypatch.setattr(DocumentLibrary, '_verify_search_source', stale)
    before = path.read_bytes()
    assert matches(panel) == []
    if mutation == 'stale':
        assert path.read_bytes() == initial + b'\n'
    else:
        assert path.read_bytes() == before
    if mutation in ('receipt', 'forged_chunk'):
        # A bad approval is not a reason to hide independently verified
        # literal evidence or allow a chunk-supplied recall marker.
        row, = matches(panel, 'deck finish')
        assert row['text'] == RAW.decode() and 'recall_reason' not in row
        assert 'recall_reasons' not in row and 'related_terms' not in row
    if mutation in ('missing', 'corrupt'):
        original.write_bytes(RAW)
        approved_match(matches(panel)[0], target, RAW)
        assert path.read_bytes() == before


def test_approved_recall_preserves_distinct_sources_with_identical_passages(tmp_path):
    path = tmp_path / 'memory.json'
    panel = panel_for(path)
    approved = upload(panel, 'chosen.txt', RAW, [LINK])
    ordinary = upload(panel, 'other.txt', RAW + b'\n')
    assert approved['source_id'] != ordinary['source_id']
    before = path.read_bytes()
    alias, = matches(panel, 'coating')
    approved_match(alias, approved, RAW)
    mixed = matches(panel, 'coating deck finish')
    assert len(mixed) == 2 and {r['source_id'] for r in mixed} == {
        approved['source_id'], ordinary['source_id']}
    assert {r['text'] for r in mixed} == {RAW.decode()}
    assert [r['source_id'] for r in mixed if 'recall_reason' in r] == [approved['source_id']]
    assert len({r['chunk_id'] for r in mixed}) == 2
    assert path.read_bytes() == before
