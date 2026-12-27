"""Actual restricted Flask receipts through the rendered Memory panel (no model)."""
import json
import re
import shutil
import subprocess

import pytest

from test_control_panel_restricted_runtime import _auth, _memory, _panel
from test_ea11a_local_chat_circuit import _link, _save_fact, FACT_FIELD
from project_guardian.local_memory_chat import LOCAL_MODEL_ENV, LocalOllama


@pytest.mark.parametrize("case", ["mode", "dirty", "full"])
def test_memory_approved_retrieval_selection(tmp_path, monkeypatch, case):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js required for rendered acceptance")
    monkeypatch.delenv(LOCAL_MODEL_ENV, raising=False)
    def forbidden(*args, **kwargs):
        pytest.fail("Memory lookup must not call model or conversation store")
    monkeypatch.setattr(LocalOllama, "_request", forbidden)
    monkeypatch.setattr(LocalOllama, "generate", forbidden)
    path = tmp_path / "memory.json"
    config = {"contained_startup": True, "disposable_root": str(tmp_path)}
    panel = _panel(_memory(path), config=config)
    monkeypatch.setattr(panel, "_conversation_store", forbidden)
    panel.orchestrator.ask_ai = forbidden
    client, auth = panel.app.test_client(), _auth(panel)
    route = "/api/restricted/v1/facts/retrieve"
    first = _save_fact(panel, "Warehouse clerk selected amber packaging.",
                       [_link("packaging_choice", ["shipping wrap"], project="cedar_deck")])
    second = _save_fact(panel, "Warehouse clerk selected violet packaging.",
                        [_link("packaging_choice", ["shipping wrap"], project="river_deck")])
    other = _save_fact(panel, "Astronomer observed Saturn in the observatory.")
    responses = {}
    def capture(key, result, status=200):
        assert result.status_code == status, result.get_json()
        responses[key] = {"status": status, "body": result.get_json()}
        return result.get_json()
    def read(key, query, approved=False, headers=None, status=200):
        body = {"query": query, **({"approved_associations": True} if approved else {})}
        return capture(key, client.post(route, headers=auth if headers is None else headers, json=body), status)
    alias = "shipping wrap for project cedar deck"
    multi = "Warehouse clerk selected packaging"
    old_bytes = path.read_bytes()
    assert read("legacyMiss", alias)["matches"] == []
    found = read("approved", alias, True)["matches"]
    assert [(r["fact_id"], r["revision"], r["recall_reason"], r["score"]) for r in found] == [
        (first, 1, "approved_association", 0)]
    rows = read("multiple", multi)["matches"]
    assert len(rows) == 2 and {r["fact_id"] for r in rows} == {first, second}
    assert read("ordinary", "Saturn observatory")["matches"][0]["fact_id"] == other
    for key, query in [
        ("ambiguous", "shipping wrap"),
        ("unknown", "shipping wrap for project unknown"),
        ("twoProjects", "shipping wrap for project cedar deck and river deck"),
        ("malformedProject", "shipping wrap for project cedar__deck"),
    ]:
        result = read(key, query, True)
        assert result["matches"] == [] and result["clarification"] == "specify_project"
    assert read("empty", "ultraviolet mandolin", True)["matches"] == []
    read("denied", alias, True, headers={}, status=401)
    read("badQuery", "", False, status=400)
    assert path.read_bytes() == old_bytes
    assert client.post("/api/chat", headers=auth,
        json={"message": alias, "use_local_model": True}).status_code == 503

    # Backend receipt for selected second row in deterministic result order.
    target = rows[1]
    replacement = "Warehouse clerk selected golden packaging."
    project = "cedar_deck" if target["fact_id"] == first else "river_deck"
    correction_url = "/api/restricted/v1/facts/" + target["fact_id"] + "/corrections"
    history_url = "/api/restricted/v1/facts/" + target["fact_id"] + "/history"
    correction = {"statement": replacement,
        "expected_revision": target["revision"], "expected_statement": target["statement"],
        FACT_FIELD: [_link("packaging_choice", ["shipping wrap"], project=project)]}
    capture("corrected", client.post(correction_url, headers=auth, json=correction))
    after = path.read_bytes()
    capture("conflict", client.post(correction_url, headers=auth, json=correction), 409)
    assert path.read_bytes() == after
    capture("history", client.get(history_url, headers=auth))
    restored = _panel(_memory(path), config=config)
    monkeypatch.setattr(restored, "_conversation_store", forbidden)
    restored.orchestrator.ask_ai = forbidden
    client, auth = restored.app.test_client(), _auth(restored)
    latest_query = "shipping wrap for project " + project.replace("_", " ")
    reopened = read("reopened", latest_query, True)["matches"]
    assert [(r["fact_id"], r["revision"], r["statement"]) for r in reopened] == [
        (target["fact_id"], 2, replacement)]
    assert path.read_bytes() == after
    html = client.get("/").get_data(as_text=True)
    script = re.search(r"<script>(.*?)</script>", html, re.S).group(1).replace(
        restored._dashboard_operator_token(), "synthetic-token-only")
    fixture = json.dumps(dict(script=script, case=case, responses=responses, route=route,
        alias=alias, multi=multi, rows=rows, first=first, other=other,
        target=target, project=project, replacement=replacement, correction=correction,
        correctionUrl=correction_url, historyUrl=history_url, latestQuery=latest_query))
    harness = r"""
const assert=require('node:assert/strict'),vm=require('node:vm');
const f=JSON.parse(require('node:fs').readFileSync(0,'utf8'));
const calls=[];
class Element {
    constructor(tag='div'){this.tag=tag;this.children=[];this.value='';this.checked=false;
        this.disabled=false;this.hidden=false;this.style={};this._text='';const c=new Set();
        this.classList={contains:x=>c.has(x),add:x=>c.add(x),remove:x=>c.delete(x)};}
    set textContent(v){this._text=String(v);this.children.forEach(x=>x.parent=null);this.children=[];}
    get textContent(){return this._text+this.children.map(x=>x.textContent).join('');}
    appendChild(x){x.parent=this;this.children.push(x);return x;}
    contains(x){return x===this||this.children.some(c=>c.contains(x));}
    addEventListener(){} setAttribute(){} removeAttribute(){} focus(){}
    set innerHTML(v){throw Error('unsafe HTML');}
}
const names=['query','include-approved','matches','id','selected-statement','correction','statement','status','history',
    ...['save','correct'].flatMap(m=>['concept','aliases','project','approve','clear','review-status'].map(k=>m+'-'+k))];
const elements=Object.fromEntries(names.map(k=>['restricted-fact-'+k,new Element()]));
for(const k of ['api-chat-message','api-chat-result','allow-labor-calculator','allow-documents-search',
    'conversation-select','save-restricted-fact','correct-restricted-fact','discard-restricted-correction']) elements[k]=new Element();
const document={body:{setAttribute(){}},createElement:t=>new Element(t),
    getElementById:k=>elements[k]||null,querySelectorAll:()=>[],addEventListener(){}};
const window={location:{href:'http://localhost/'}};
const context={window,document,console:{log(){},error(){}},localStorage:{getItem:()=>null},
    setInterval(){},setTimeout(){},fetch(url,opts={}){
        return new Promise((resolve,reject)=>calls.push({url,opts,reject,
            reply(status,body){resolve({status,ok:status>=200&&status<300,
                text:async()=>JSON.stringify(body),json:async()=>body});},
            bad(){resolve({status:200,ok:true,text:async()=>'<PRIVATE_PATH>'});}}));
    }};
vm.runInNewContext(f.script,context);
const el=k=>elements['restricted-fact-'+k],status=()=>el('status').textContent;
const tick=()=>new Promise(setImmediate);
function take(url=f.route,method='POST'){
    const c=calls.shift();assert.equal(c?.url,url);assert.equal(c.opts.method||'GET',method);
    assert.equal(c.opts.headers['X-Elysia-Identity'],'dashboard-operator');
    assert.equal(c.opts.headers['X-Elysia-Token'],'synthetic-token-only');return c;
}
function respond(c,key){const r=f.responses[key];c.reply(r.status,r.body);}
function buttons(root=el('matches')){return root.children.flatMap(x=>x.tag==='button'?[x]:buttons(x));}
function selected(id,revision,statement){
    assert.equal(window._restrictedFactId||'',id);
    if(id){assert.equal(window._restrictedFactRevision,revision);assert.equal(window._restrictedFactStatement,statement);}
}
function noTarget(){selected('');assert.equal(buttons().length,0);assert.equal(el('selected-statement').textContent,'');}
function setQuery(query,approved=false){
    el('query').value=query;el('include-approved').checked=approved;
    if(window.invalidateRestrictedFactRetrieval)window.invalidateRestrictedFactRetrieval();
}
function start(query,approved=false,strict=true){
    setQuery(query,approved);const promise=window.retrieveRestrictedFacts();const req=take();
    if(strict)assert.deepEqual(JSON.parse(req.opts.body),{query,...(approved?{approved_associations:true}:{})});
    return {promise,req};
}
async function lookup(key,query,approved=false){
    const x=start(query,approved);respond(x.req,key);await x.promise;
}
function click(id){const b=buttons().find(x=>x.textContent.includes(id));assert.ok(b);b.onclick();return b;}
function dirty(text='Unfinished replacement statement.'){
    el('correction').value=text;el('correct-concept').value='packaging_choice';
    el('correct-aliases').value='shipping wrap';el('correct-project').value=f.project;
    el('correct-approve').checked=true;window.reviewRestrictedFactAssociation('correct');
}
function discard(){window.discardRestrictedCorrectionDraft();assert.equal(el('correction').value,'');
    assert.equal(el('correct-aliases').value,'');assert.equal(el('correct-approve').checked,false);
    assert.equal(window._restrictedFactApprovals.correct,undefined);}
(async()=>{
    if(f.case==='mode'){
        await lookup('legacyMiss',f.alias);noTarget();
        const x=start(f.alias,true);respond(x.req,'approved');await x.promise;
        selected(f.first,1,f.responses.approved.body.matches[0].statement);
        assert.match(el('matches').textContent,/Approved association/);
        return;
    }
    if(f.case==='dirty'){
        const x=start(f.multi,false,false);respond(x.req,'multiple');await x.promise;
        const first=f.rows[0],second=f.rows[1];
        click(first.fact_id);dirty();click(second.fact_id);
        selected(first.fact_id,1,first.statement);assert.equal(el('correction').value,'Unfinished replacement statement.');
        return;
    }

    // Independent Save and Chat values must never be changed by Memory retrieval.
    el('statement').value='Unsaved independent synthetic statement.';
    el('save-concept').value='separate_choice';el('save-aliases').value='separate alias';
    el('save-approve').checked=true;window.reviewRestrictedFactAssociation('save');
    const approval=JSON.stringify(window._restrictedFactApprovals.save);
    elements['api-chat-message'].value='Unsent Chat draft';elements['api-chat-result'].textContent='Prior Chat receipt';
    elements['allow-labor-calculator'].checked=elements['allow-documents-search'].checked=true;
    window._activeConversationId='fixture-conversation';elements['conversation-select'].value='fixture-conversation';
    function unchanged(){
        assert.equal(el('statement').value,'Unsaved independent synthetic statement.');
        assert.equal(el('save-approve').checked,true);assert.equal(JSON.stringify(window._restrictedFactApprovals.save),approval);
        assert.equal(elements['api-chat-message'].value,'Unsent Chat draft');
        assert.equal(elements['api-chat-result'].textContent,'Prior Chat receipt');
        assert.equal(elements['allow-labor-calculator'].checked&&elements['allow-documents-search'].checked,true);
        assert.equal(window._activeConversationId,'fixture-conversation');
    }
    await lookup('legacyMiss',f.alias);noTarget();
    await lookup('approved',f.alias,true);selected(f.first,1,f.responses.approved.body.matches[0].statement);
    assert.match(el('matches').textContent,/Approved association/);
    assert.doesNotMatch(el('matches').textContent,/score|memory_store|dashboard-operator|filepath/);
    const oldButton=buttons()[0];
    await lookup('multiple',f.multi);selected('');assert.equal(buttons().length,2);
    assert.match(el('matches').textContent,/Lexical match/);
    assert.match(status(),/Select/);oldButton.onclick();selected('');
    click(f.rows[1].fact_id);selected(f.rows[1].fact_id,1,f.rows[1].statement);
    dirty();const retained=JSON.stringify(window._restrictedFactApprovals.correct);
    click(f.rows[0].fact_id);selected(f.rows[1].fact_id,1,f.rows[1].statement);
    assert.equal(JSON.stringify(window._restrictedFactApprovals.correct),retained);
    window.retrieveRestrictedFacts();assert.equal(calls.length,0);assert.match(status(),/unfinished correction/i);
    discard();click(f.rows[0].fact_id);selected(f.rows[0].fact_id,1,f.rows[0].statement);
    unchanged();

    // Current result actions and async response are invalidated even on away/back edit.
    const staleButton=buttons()[0];const x=start(f.multi);staleButton.onclick();selected('');
    el('query').value='changed';window.invalidateRestrictedFactRetrieval();el('query').value=f.multi;
    window.invalidateRestrictedFactRetrieval();respond(x.req,'multiple');await x.promise;noTarget();
    let y=start(f.alias,true);el('include-approved').checked=false;window.invalidateRestrictedFactRetrieval();
    el('include-approved').checked=true;window.invalidateRestrictedFactRetrieval();
    respond(y.req,'approved');await y.promise;noTarget();
    y=start(f.alias,true);el('correction').value='Typed during retrieval.';
    respond(y.req,'approved');await y.promise;noTarget();
    assert.equal(el('correction').value,'Typed during retrieval.');assert.match(status(),/unfinished correction/i);discard();
    const older=start(f.alias,true),newer=start('Saturn observatory');
    respond(newer.req,'ordinary');await newer.promise;respond(older.req,'approved');await older.promise;
    selected(f.other,1,f.responses.ordinary.body.matches[0].statement);
    for(const flag of ['_restrictedSavePending','_restrictedCorrectPending']){
        window[flag]=true;const b=buttons()[0];b.onclick();window.retrieveRestrictedFacts();
        assert.equal(calls.length,0);selected(f.other,1,f.responses.ordinary.body.matches[0].statement);window[flag]=false;
    }
    for(const [key,q] of [['ambiguous','shipping wrap'],['unknown','shipping wrap for project unknown'],
        ['twoProjects','shipping wrap for project cedar deck and river deck'],
        ['malformedProject','shipping wrap for project cedar__deck']]){
        await lookup('approved',f.alias,true);const prior=buttons()[0];
        await lookup(key,q,true);noTarget();assert.match(status(),/Specify a project/);
        prior.onclick();noTarget();
    }
    await lookup('empty','ultraviolet mandolin',true);noTarget();assert.match(status(),/No current fact/);
    await lookup('denied',f.alias,true);noTarget();assert.match(status(),/authentication denied/);
    await lookup('badQuery','');noTarget();assert.match(status(),/request failed/);
    for(const mutate of [
        d=>delete d.matches,d=>d.matches[0].current=false,d=>d.matches[0].revision='1',
        d=>d.matches[0].statement=null,d=>d.matches[0].recall_reason='PRIVATE_PATH',
        d=>d.matches.push({...d.matches[0],statement:'Different valid-looking statement.'}),
        d=>d.clarification='specify_project',d=>d.clarification='PRIVATE_PATH',d=>d.query='wrong query',
    ]){
        y=start(f.alias,true);const d=structuredClone(f.responses.approved.body);mutate(d);
        y.req.reply(200,d);await y.promise;noTarget();assert.match(status(),/invalid/i);
        assert.doesNotMatch(status(),/PRIVATE_PATH/);
    }
    y=start(f.alias,true);y.req.bad();await y.promise;noTarget();assert.doesNotMatch(status(),/PRIVATE_PATH/);
    y=start(f.alias,true);y.req.reject(Error('PRIVATE_PATH'));await y.promise;noTarget();
    assert.doesNotMatch(status(),/PRIVATE_PATH/);
    // Exact duplicates collapse, harmless metadata is never rendered.
    y=start(f.alias,true);const d=structuredClone(f.responses.approved.body);d.matches[0].actor='PRIVATE_ACTOR';
    d.matches[0].previous_statement='PRIVATE_PREVIOUS';d.matches.push(structuredClone(d.matches[0]));
    y.req.reply(200,d);await y.promise;assert.equal(buttons().length,1);
    assert.doesNotMatch(el('matches').textContent+status(),/PRIVATE_ACTOR|PRIVATE_PREVIOUS/);

    await lookup('multiple',f.multi);selected('');click(f.target.fact_id);selected(f.target.fact_id,1,f.target.statement);
    dirty(f.replacement);const firstWrite=window.correctRestrictedFact(),wr=take(f.correctionUrl);
    assert.deepEqual(JSON.parse(wr.opts.body),f.correction);
    respond(wr,'conflict');await firstWrite;noTarget();assert.equal(el('correction').value,f.replacement);
    assert.equal(el('correct-approve').checked,false);
    window.retrieveRestrictedFacts();assert.equal(calls.length,0);discard();
    await lookup('multiple',f.multi);click(f.target.fact_id);dirty(f.replacement);
    const write=window.correctRestrictedFact(),req=take(f.correctionUrl);
    assert.deepEqual(JSON.parse(req.opts.body),f.correction);respond(req,'corrected');await write;
    respond(take(f.historyUrl,'GET'),'history');await tick();
    selected(f.target.fact_id,2,f.replacement);assert.equal(el('correction').value,'');
    assert.equal(el('correct-approve').checked,false);assert.equal(buttons().length,0);
    await lookup('reopened',f.latestQuery,true);selected(f.target.fact_id,2,f.replacement);
    unchanged();assert.equal(calls.length,0);
})().catch(e=>{process.stderr.write(String(e.stack));process.exitCode=1;});
"""
    result = subprocess.run([node, "-e", harness], input=fixture, capture_output=True,
                            text=True, encoding="utf-8", timeout=30)
    assert result.returncode == 0, result.stderr
    if case == "full":
        assert 'id="restricted-fact-include-approved"' in html
        assert "Include approved recall phrases" in html
        assert 'id="discard-restricted-correction"' in html
