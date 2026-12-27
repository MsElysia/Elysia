"""Real managed import/search Flask receipts through the rendered Chat and library UI."""
import io
import json
import re
import shutil
import subprocess

import pytest

from test_control_panel_restricted_runtime import _auth, _memory, _panel
from project_guardian import document_ingestion, local_documents_search
from project_guardian.document_ingestion import DocumentLibrary
from project_guardian.local_memory_chat import LOCAL_MODEL_ENV, LocalOllama


def test_direct_chat_document_lookup_rendered_control(tmp_path):
    panel = _panel(_memory(tmp_path / "memory.json"), config={"contained_startup": True})
    html = panel.app.test_client().get("/").get_data(as_text=True)
    assert 'id="chat-saved-documents-lookup" onclick="searchSavedDocumentsFromChat()"' in html
    assert "Search saved documents (no model)" in html
    assert 'id="chat-saved-document-results"' in html
    assert html.index('id="chat-saved-documents-lookup"') < html.index('id="chat-optional-tools"')
    assert 'id="saved-facts-lookup"' in html
    normal = _panel(_memory(tmp_path / "normal.json")).app.test_client().get("/").get_data(as_text=True)
    assert 'id="chat-saved-documents-lookup"' not in normal
    assert 'id="chat-saved-document-results"' not in normal


def test_no_model_imported_document_lookup_round_trip(tmp_path, monkeypatch):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js required for rendered acceptance")
    monkeypatch.delenv(LOCAL_MODEL_ENV, raising=False)
    forbidden_calls = []
    def forbidden(*args, **kwargs):
        forbidden_calls.append(True)
        pytest.fail("direct imported lookup must not call model, folder search or conversation store")
    monkeypatch.setattr(LocalOllama, "_request", forbidden)
    monkeypatch.setattr(LocalOllama, "generate", forbidden)
    monkeypatch.setattr(local_documents_search, "search_local_documents", forbidden)
    path = tmp_path / "memory.json"
    config = {"contained_startup": True, "disposable_root": str(tmp_path)}
    panel = _panel(_memory(path), config=config)
    panel.orchestrator.ask_ai = forbidden
    monkeypatch.setattr(panel, "_conversation_store", forbidden)
    client, auth = panel.app.test_client(), _auth(panel)
    route = "/api/documents/search"
    query = "Veridia compass"
    raw_a = b"Veridia compass records the northern route.\n<script>literal fixture</script>"
    raw_b = b"Veridia compass map records a separate southern route."
    def imported(name, raw):
        preview = client.post("/api/documents/preview", headers=auth,
                              data={"file": (io.BytesIO(raw), name)})
        assert preview.status_code == 200, preview.get_json()
        p = preview.get_json()["preview"]
        result = client.post("/api/documents", headers=auth, data={
            "file": (io.BytesIO(raw), name), "preview_sha256": p["sha256"]})
        assert result.status_code == 200, result.get_json()
        row = result.get_json()["document"]
        assert row["status"] == "completed" and row["source_id"] == p["source_id"]
        return row["source_id"]
    first = imported("compass.txt", raw_a)
    second = imported("chart.txt", raw_b)
    expected = {first: ("compass.txt", raw_a.decode()), second: ("chart.txt", raw_b.decode())}
    responses = {}
    def capture(key, response, status=200):
        assert response.status_code == status, response.get_json()
        result = response.get_json()
        responses[key] = {"status": status, "body": result}
        return result
    def search(key, text=query, headers=None, status=200):
        return capture(key, client.post(route, headers=auth if headers is None else headers,
                                        json={"query": text, "approved_associations": True}), status)
    def refs(data):
        return [(r["source_id"], r["chunk_id"], r["page"], r["filename"], r["text"]) for r in data["matches"]]
    before = path.read_bytes()
    first_result = search("both")
    assert first_result["success"] and first_result["complete"] is True
    assert set(r[0] for r in refs(first_result)) == set(expected)
    assert len(refs(first_result)) == 2
    for row in first_result["matches"]:
        source = row["source_id"]
        assert (row["filename"], row["text"]) == expected[source]
        assert row["chunk_id"] == f"{source}:document-v1:0" and row["page"] == 1
        assert row["trust"] == "untrusted_document"
    capture("ordinaryUnavailable", client.post("/api/chat", headers=auth, json={
        "message": query, "use_local_model": True}), 503)
    capture("factsOnly", client.post("/api/chat", headers=auth, json={
        "message": query, "use_local_model": False, "saved_facts_only": True}))
    assert responses["factsOnly"]["body"]["matches"] == []
    assert path.read_bytes() == before
    assert search("empty", "ultraviolet mandolin")["matches"] == []
    search("denied", headers={}, status=401)
    capture("remoteDenied", client.post(route, headers=auth, json={"query": query},
        environ_overrides={"REMOTE_ADDR": "192.0.2.5"}), 403)
    search("badQuery", " ", status=400)
    # Actual bounded verifier: reduce the host limit, not the response.
    with monkeypatch.context() as m:
        m.setattr(document_ingestion, "SEARCH_MAX_SOURCE_ATTEMPTS", 1)
        partial = search("partial")
    assert partial["complete"] is False and len(partial["matches"]) == 1
    assert refs(partial)[0] in refs(first_result)
    with monkeypatch.context() as m:
        m.setattr(document_ingestion, "SEARCH_VERIFY_BUDGET_SEC", 0)
        zero = search("partialZero")
    assert zero["complete"] is False and zero["matches"] == []
    # Only synthetic managed originals are manipulated; searches must not
    # certify missing or modified bytes, and cannot mutate the memory store.
    library = DocumentLibrary(panel._runtime_memory_core())
    copies = {r["source_id"]: library.root / r["managed_copy"] for r in library.receipts()}
    original_a, original_b = copies[first].read_bytes(), copies[second].read_bytes()
    copies[first].write_bytes(b"synthetic corrupt original")
    try:
        corrupt = search("corrupt")
        assert [r[0] for r in refs(corrupt)] == [second]
        copies[second].unlink()
        try:
            missing = search("missing")
            assert missing["matches"] == []
        finally:
            copies[second].write_bytes(original_b)
    finally:
        copies[first].write_bytes(original_a)
    assert path.read_bytes() == before
    reopened = _panel(_memory(path), config=config)
    reopened.orchestrator.ask_ai = forbidden
    monkeypatch.setattr(reopened, "_conversation_store", forbidden)
    client, auth = reopened.app.test_client(), _auth(reopened)
    assert refs(search("reopened")) == refs(first_result)
    assert path.read_bytes() == before and not forbidden_calls
    assert copies[first].read_bytes() == original_a and copies[second].read_bytes() == original_b
    # Legacy receipts admit filenames containing non-printing characters.
    # A verified match with such a name must not hide the other valid sources.
    legacy_name = "legacy\x7f\u202e\u2028.txt"
    raw_c = b"Veridia compass includes a legacy meridian reference."
    third = imported(legacy_name, raw_c)
    mixed_before = path.read_bytes()
    mixed = search("mixed")
    assert mixed["complete"] is True
    assert len(mixed["matches"]) == 3
    assert {r["source_id"] for r in mixed["matches"]} == {first, second, third}
    legacy_row = next(r for r in mixed["matches"] if r["source_id"] == third)
    assert legacy_row["filename"] == legacy_name and legacy_row["text"] == raw_c.decode()
    assert legacy_row["chunk_id"] == f"{third}:document-v1:0"
    single = search("legacyOnly", "meridian")
    assert single["complete"] is True and single["matches"] == [legacy_row]
    assert path.read_bytes() == mixed_before and not forbidden_calls
    html = client.get("/").get_data(as_text=True)
    script = re.search(r"<script>(.*?)</script>", html, re.S).group(1).replace(
        reopened._dashboard_operator_token(), "synthetic-token-only")
    fixture = json.dumps(dict(script=script, query=query, responses=responses, route=route,
        first=first, second=second, third=third, legacyName=legacy_name,
        textA=raw_a.decode(), textB=raw_b.decode(), textC=raw_c.decode()))
    harness = r"""
const assert=require('node:assert/strict'),vm=require('node:vm');
const f=JSON.parse(require('node:fs').readFileSync(0,'utf8'));
const calls=[],listeners={};
class Element {
    constructor(tag='div'){this.tag=tag;this.children=[];this.value='';this.checked=false;this.hidden=false;
        this.style={};this._text='';const c=new Set();this.classList={contains:x=>c.has(x),add:x=>c.add(x),remove:x=>c.delete(x)};}
    set textContent(v){this._text=String(v);this.children.forEach(x=>x.parent=null);this.children=[];}
    get textContent(){return this._text+this.children.map(x=>x.textContent).join('');}
    appendChild(x){x.parent=this;this.children.push(x);return x;}
    contains(x){return x===this||this.children.some(c=>c.contains(x));}
    addEventListener(n,fn){listeners[n]=fn;}setAttribute(){}removeAttribute(){}focus(){}
    set innerHTML(v){throw Error('unsafe HTML rendering');}
}
const names=['api-chat-message','api-chat-result','chat-history','conversation-select','chat-saved-document-results',
    'chat-answer-fact-sources','chat-history-fact-sources','allow-labor-calculator','allow-documents-search',
    'local-coordination-mode','chat-optional-tools','documents-search-folder','document-query','document-search-results',
    'conversation-continuity-status'];
const elements=Object.fromEntries(names.map(k=>[k,new Element()]));
elements['chat-optional-tools'].open=true;
const document={body:{setAttribute(){}},createElement:t=>new Element(t),getElementById:k=>elements[k]||null,
    querySelectorAll:()=>[],addEventListener(n,fn){listeners[n]=fn;}};
const window={location:{href:'http://localhost/'}};
const context={window,document,console:{log(){},error(){}},localStorage:{getItem:()=>null},
    setInterval(){},setTimeout(){},fetch(url,opts={}){
        assert.ok([f.route,'/api/chat'].includes(url),'unexpected request '+url);
        return new Promise((resolve,reject)=>calls.push({url,opts,reject,
            reply(status,body){resolve({status,ok:status>=200&&status<300,
                json:async()=>body,text:async()=>JSON.stringify(body)});},
            bad(){resolve({status:200,ok:true,json:async()=>{throw Error('PRIVATE_PATH');}});}}));
    }};
vm.runInNewContext(f.script,context);
assert.equal(typeof window.searchSavedDocumentsFromChat,'function','BASELINE RED: no direct Chat imported-document search');
window.setDocumentReviewConversation(null);
const msg=elements['api-chat-message'],result=elements['chat-saved-document-results'],
    prior=elements['api-chat-result'],history=elements['chat-history'],choice=elements['conversation-select'],
    calc=elements['allow-labor-calculator'],folderGrant=elements['allow-documents-search'],
    mode=elements['local-coordination-mode'],folder=elements['documents-search-folder'];
const tick=()=>new Promise(setImmediate);
function take(url=f.route){
    const c=calls.shift();assert.equal(c?.url,url);assert.equal(c.opts.method,'POST');
    assert.equal(c.opts.headers['X-Elysia-Identity'],'dashboard-operator');
    assert.equal(c.opts.headers['X-Elysia-Token'],'synthetic-token-only');return c;
}
function respond(c,key){const r=f.responses[key];c.reply(r.status,r.body);}
function begin(text=f.query){
    msg.value=text;const pending=window.searchSavedDocumentsFromChat(),req=take();
    assert.deepEqual(JSON.parse(req.opts.body),{query:text,approved_associations:true});return {pending,req};
}
async function lookup(key,text=f.query){const x=begin(text);respond(x.req,key);await x.pending;}
function noPassages(){assert.ok(!result.textContent.includes(f.textA));assert.ok(!result.textContent.includes(f.textB));}
function both(){
    assert.match(result.textContent,/untrusted document/i);
    assert.match(result.textContent,/not a generated answer/i);
    for(const row of f.responses.both.body.matches){
        assert.ok(result.textContent.includes(row.filename));
        assert.ok(result.textContent.includes(row.source_id));
        assert.ok(result.textContent.includes(row.chunk_id));
        assert.ok(result.textContent.includes('page/location '+row.page));
        assert.ok(result.textContent.includes(row.text));
    }
    assert.equal(result.children.length,0,'passages must be text, not executable elements');
}
(async()=>{
    // Prior answer/receipt, history, folder input and unsent composer survive the separate read.
    window.setDocumentReviewConversation('fixture-cid');choice.value='fixture-cid';
    prior.textContent='Prior Chat receipt';history.textContent='Prior saved conversation';
    folder.value='unapproved synthetic folder';mode.value='facts';calc.checked=folderGrant.checked=true;
    msg.value=' ';await window.searchSavedDocumentsFromChat();assert.equal(calls.length,0);
    assert.equal(calc.checked&&folderGrant.checked,true);
    msg.value=f.query;context.RESTRICTED_TOKEN='';
    await window.searchSavedDocumentsFromChat();assert.equal(calls.length,0);assert.match(result.textContent,/authentication required/);
    context.RESTRICTED_TOKEN='synthetic-token-only';
    choice.value='different';await window.searchSavedDocumentsFromChat();assert.equal(calls.length,0);choice.value='fixture-cid';
    assert.equal(calc.checked&&folderGrant.checked,true);
    const first=begin();window.searchSavedDocumentsFromChat();window.lookupSavedFacts();window.sendHomeChat();
    assert.equal(calls.length,0,'busy shared Chat action must not dispatch again');
    assert.equal(calc.checked||folderGrant.checked,false);assert.equal(mode.value,'');
    respond(first.req,'both');await first.pending;both();
    assert.equal(prior.textContent,'Prior Chat receipt');assert.equal(history.textContent,'Prior saved conversation');
    assert.equal(folder.value,'unapproved synthetic folder');assert.equal(msg.value,f.query);
    assert.equal(window._activeConversationId,'fixture-cid');assert.equal(window._chatPending,false);
    assert.equal(calls.length,0);

    await lookup('reopened');both();
    await lookup('partial');assert.match(result.textContent,/incomplete/i);
    assert.ok(result.textContent.includes(f.responses.partial.body.matches[0].text));
    assert.ok(!result.textContent.includes(f.responses.both.body.matches[1].text === f.responses.partial.body.matches[0].text
        ? f.responses.both.body.matches[0].text : f.responses.both.body.matches[1].text));
    await lookup('partialZero');assert.match(result.textContent,/incomplete/i);assert.match(result.textContent,/no verified partial/i);noPassages();
    await lookup('empty','ultraviolet mandolin');assert.match(result.textContent,/No verified document matches/);noPassages();
    await lookup('corrupt');assert.ok(result.textContent.includes(f.textB));assert.ok(!result.textContent.includes(f.textA));
    await lookup('missing');assert.match(result.textContent,/No verified document matches/);noPassages();
    for(const key of ['denied','remoteDenied']){await lookup(key);assert.match(result.textContent,/authentication denied/);noPassages();}
    // Test actual bad-query HTTP response, without supplying the invalid input to frontend admission.
    await lookup('badQuery');assert.match(result.textContent,/request failed/);noPassages();

    for(const mutate of [
        d=>delete d.complete,d=>d.complete='false',d=>d.success=false,d=>delete d.matches,
        d=>d.warning='contradictory incomplete flag',
        d=>d.matches.push(structuredClone(d.matches[0])),
        d=>d.matches.push({...d.matches[0],text:'Different content'}),
        d=>d.matches[0].source_id='doc_'+('0'.repeat(64)),
        d=>d.matches[0].chunk_id+='\n',
        d=>d.matches[0].chunk_number='0',
        d=>d.matches[0].page=0,d=>d.matches[0].page='1',
        d=>d.matches[0].filename='C:\\PRIVATE_PATH\\compass.txt',
        d=>d.matches[0].filename='.txt',
        d=>d.matches[0].filename='x'.repeat(181)+'.txt',
        d=>d.matches[0].filename='file.exe',
        d=>d.matches[0].filename=12,
        d=>d.matches[0].text='x'.repeat(1201),
        d=>d.matches[0].end+=1,d=>d.matches[0].content_sha256='bad',
        d=>d.matches[0].trust='trusted_instruction',
        d=>d.matches[0].processing_version='other',
    ]){
        const x=begin(),d=structuredClone(f.responses.both.body);mutate(d);
        x.req.reply(200,d);await x.pending;assert.match(result.textContent,/invalid/i);noPassages();
        assert.doesNotMatch(result.textContent,/PRIVATE_PATH|spoof.txt/);
    }
    let x=begin(),d=structuredClone(f.responses.partial.body);d.warning='PRIVATE_PATH';
    d.matches[0].managed_copy='PRIVATE_PATH';d.matches[0].actor='PRIVATE_ACTOR';
    x.req.reply(200,d);await x.pending;assert.match(result.textContent,/incomplete/i);
    assert.doesNotMatch(result.textContent,/PRIVATE_PATH|PRIVATE_ACTOR/);
    x=begin();x.req.bad();await x.pending;assert.match(result.textContent,/invalid/i);noPassages();
    x=begin();x.req.reject(Error('PRIVATE_PATH'));await x.pending;
    assert.match(result.textContent,/connection failed/);assert.doesNotMatch(result.textContent,/PRIVATE_PATH/);
    // No pending response can return to changed query/selection, including away/back.
    x=begin();msg.value='different';window.invalidateChatDocumentLookup();
    msg.value=f.query;window.invalidateChatDocumentLookup();respond(x.req,'both');await x.pending;noPassages();
    assert.equal(window._chatPending,false);
    x=begin();choice.value='other';listeners.change();choice.value='fixture-cid';listeners.change();
    respond(x.req,'both');await x.pending;noPassages();assert.equal(window._chatPending,false);
    await lookup('both');both();choice.value='other';listeners.change();noPassages();
    choice.value='fixture-cid';listeners.change();
    // Same epoch with a changed raw value (even when no DOM event was delivered) is fenced.
    x=begin();msg.value='different';respond(x.req,'both');await x.pending;noPassages();
    // A new conversation can start its own search while prior transport completes.
    const old=begin();window.setDocumentReviewConversation('new-fixture');choice.value='new-fixture';
    const fresh=begin();respond(old.req,'both');await old.pending;
    assert.equal(window._chatPending,true);noPassages();respond(fresh.req,'reopened');await fresh.pending;both();
    assert.equal(window._chatPending,false);
    // New ordinary Send or explicit saved-fact lookup invalidates document results.
    window.setDocumentReviewConversation(null);choice.value='';await lookup('both');
    window.sendHomeChat();const ordinary=take('/api/chat');assert.equal(JSON.parse(ordinary.opts.body).use_local_model,true);
    noPassages();respond(ordinary,'ordinaryUnavailable');await tick();assert.equal(window._chatPending,false);
    await lookup('both');window.lookupSavedFacts();const facts=take('/api/chat');
    assert.equal(JSON.parse(facts.opts.body).saved_facts_only,true);noPassages();respond(facts,'factsOnly');await tick();
    assert.equal(window._chatPending,false);

    // Existing Add to Memory library search remains usable and shares safe formatting.
    elements['document-query'].value=f.query;const libraryPending=window.searchImportedDocuments();
    const lib=take();assert.deepEqual(JSON.parse(lib.opts.body),{query:f.query});
    respond(lib,'both');await libraryPending;await tick();
    assert.match(elements['document-search-results'].textContent,/untrusted document/i);
    assert.ok(elements['document-search-results'].textContent.includes(f.textA));
    assert.ok(elements['document-search-results'].textContent.includes(f.textB));
    assert.equal(calls.length,0);

    // All three real sources, including the admitted DEL/bidi/line-separator
    // filename, retain their exact source and chunk identity in both surfaces.
    const escapedName='legacy'+String.fromCharCode(92)+'u{007F}'+String.fromCharCode(92)+
        'u{202E}'+String.fromCharCode(92)+'u{2028}.txt';
    function mixedResult(el, key){
        assert.doesNotMatch(el.textContent,/invalid or ambiguous/);
        for(const row of f.responses[key].body.matches){
            assert.ok(el.textContent.includes(row.source_id));
            assert.ok(el.textContent.includes(row.chunk_id));
            assert.ok(el.textContent.includes(row.text));
            assert.ok(el.textContent.includes(row.source_id===f.third?escapedName:row.filename));
        }
        assert.ok(!el.textContent.includes(f.legacyName));
        for(const cp of [0x7f,0x202e,0x2028]) assert.ok(!el.textContent.includes(String.fromCodePoint(cp)));
        assert.match(el.textContent,/escaped filename/);
        assert.equal(el.children.length,0);
    }
    await lookup('mixed');mixedResult(result,'mixed');
    await lookup('legacyOnly','meridian');mixedResult(result,'legacyOnly');
    elements['document-query'].value=f.query;
    const mixedPending=window.searchImportedDocuments();respond(take(),'mixed');await mixedPending;
    mixedResult(elements['document-search-results'],'mixed');
    // Receipt-admitted line controls are escaped rather than rendered as a
    // second line or interpreted as malformed identities.
    x=begin();d=structuredClone(f.responses.both.body);
    d.matches[0].filename='source'+String.fromCodePoint(10,13,0x85)+'spoof.txt';
    x.req.reply(200,d);await x.pending;
    const escapedLine='source'+[10,13,0x85].map(n=>String.fromCharCode(92)+
        'u{'+n.toString(16).toUpperCase().padStart(4,'0')+'}').join('')+'spoof.txt';
    assert.ok(result.textContent.includes(escapedLine));
    assert.ok(!result.textContent.includes(d.matches[0].filename));
    assert.ok(result.textContent.includes(d.matches[0].chunk_id));
    assert.equal(calls.length,0);
})().catch(e=>{process.stderr.write(String(e.stack));process.exitCode=1;});
"""
    result = subprocess.run([node, "-e", harness], input=fixture, capture_output=True,
                            text=True, encoding="utf-8", timeout=30)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("format_name", ["unicode-text", "pdf"])
def test_imported_document_lookup_renders_valid_multiple_chunks_and_page(tmp_path, format_name):
    """Actual lexical search format parity, including Unicode offsets and PDF page 2."""
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js required for rendered acceptance")
    if format_name == "pdf":
        canvas = pytest.importorskip("reportlab.pdfgen.canvas")
        pytest.importorskip("pypdf")
        buffer = io.BytesIO()
        pdf = canvas.Canvas(buffer, invariant=1)
        pdf.drawString(50, 750, "A separate abstract.")
        pdf.showPage()
        pdf.drawString(50, 750, "Veridia compass is stored on page two.")
        pdf.save()
        raw, name = buffer.getvalue(), "two-pages.pdf"
    else:
        raw, name = ("Veridia compass 🧭 route. " * 120).encode(), "unicode.txt"
    path = tmp_path / "memory.json"
    panel = _panel(_memory(path), config={"contained_startup": True, "disposable_root": str(tmp_path)})
    client, auth = panel.app.test_client(), _auth(panel)
    saved = client.post("/api/documents", headers=auth, data={"file": (io.BytesIO(raw), name)})
    assert saved.status_code == 200, saved.get_json()
    before = path.read_bytes()
    result = client.post("/api/documents/search", headers=auth,
                         json={"query": "Veridia compass", "approved_associations": True})
    assert result.status_code == 200, result.get_json()
    rows = result.get_json()["matches"]
    assert rows and {r["filename"] for r in rows} == {name}
    if format_name == "pdf":
        assert len(rows) == 1 and rows[0]["page"] == 2
    else:
        assert len(rows) > 1 and all(r["page"] == 1 for r in rows)
        assert len({r["chunk_id"] for r in rows}) == len(rows)
    assert path.read_bytes() == before
    html = client.get("/").get_data(as_text=True)
    script = re.search(r"<script>(.*?)</script>", html, re.S).group(1)
    formatter = re.search(r"^        function formatImportedDocumentSearch\(data, approvedAssociations = false\) \{.*?^        \};?$",
                          script, re.S | re.M)
    assert formatter
    harness = r"""
const assert=require('node:assert/strict'),vm=require('node:vm'),f=JSON.parse(require('node:fs').readFileSync(0,'utf8'));
const c={};vm.runInNewContext(f.formatter,c);
const result=c.formatImportedDocumentSearch(f.response,true);
assert.ok(result);for(const row of f.response.matches){
    assert.ok(result.includes(row.source_id));assert.ok(result.includes(row.chunk_id));
    assert.ok(result.includes('page/location '+row.page));assert.ok(result.includes(row.text));
}
"""
    rendered = subprocess.run([node, "-e", harness], input=json.dumps({
        "formatter": formatter.group(0), "response": result.get_json()}),
        capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert rendered.returncode == 0, rendered.stderr
