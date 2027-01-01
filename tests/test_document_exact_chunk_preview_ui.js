const assert = require('node:assert/strict');
const fs = require('node:fs');
const {createHash, webcrypto} = require('node:crypto');
global.window = global;
Object.defineProperty(global, 'crypto', {value:webcrypto, configurable:true});
class Element {
  constructor(tag) { this.tagName=tag; this.children=[]; this.events={}; this.value=''; this.checked=false; this.disabled=false; this._text=''; }
  set textContent(v) { this._text=v; this.children=[]; }
  get textContent() { return this._text; }
  appendChild(child) { this.children.push(child); child.parent=this; return child; }
  remove() { if(this.parent) this.parent.children=this.parent.children.filter(x=>x!==this); }
  addEventListener(name, fn) { this.events[name]=fn; }
  fire(name) { if(this.events[name]) return this.events[name](); }
}
const elements = Object.fromEntries(['document-files','document-import-button','document-preview-button',
  'document-import-status','document-preview','document-association-reviews','conversation-select']
  .map(id=>[id,new Element(id)]));
elements['document-files'].files=[];
global.document={getElementById:id=>elements[id]||null,createElement:tag=>new Element(tag)};
global.FormData=class { constructor(){this.fields={};} append(k,v){(this.fields[k] ||= []).push(v);} };
global.restrictedUploadHeaders=()=>({'X-Elysia-Identity':'dashboard-operator','X-Elysia-Token':'offline-fixture'});
window.refreshDocumentLibrary=()=>{};
window._activeConversationId='conv-fixture';
const hash=text=>createHash('sha256').update(text).digest('hex');
const raw='A'.repeat(1000)+'B'.repeat(1000)+'C'.repeat(700);
const sha=hash(raw), source='doc_'+sha, version='document-v1';
const normal={filename:'multi.txt',sha256:sha,source_id:source,file_type:'.txt',page_count:1,chunk_count:3,
  char_count:raw.length,chunk_settings:{target_chars:1000,overlap_chars:200,processing_version:version},
  preview_text:raw,already_imported:false,association_available:false,chunk_preview_available:true};
const row=(n,p=normal)=>{
  const start=n*1000, text=raw.slice(start,start+1200);
  return {source_id:p.source_id,preview_sha256:p.sha256,processing_version:version,chunk_number:n,
    chunk_id:p.source_id+':'+version+':'+n,content_sha256:hash(text),chunk_count:p.chunk_count,
    page:1,start,end:start+text.length,text};
};
normal.chunk_preview_manifest=Array.from({length:normal.chunk_count},(_,i)=>{
  const {start,end,content_sha256}=row(i);
  return {start,end,content_sha256};
});
let p=normal, chunkCalls=[], adviceCalls=[], saveCalls=[], previewCalls=0;
let nextChunk=n=>({success:true,chunk:row(n)}), nextSave=()=>({success:true,document:{
  ...p,status:'completed',duplicate:false}});
function adviceFor(c) {
  const {text,...chunk}=c;
  return {success:true,chunk,suggestion:{concept:'test_concept',aliases:['test phrase'],evidence:text.slice(0,8)},
    model:'fixture-local:1',prompt_version:'document-concept-v1'};
}
let nextAdvice=n=>adviceFor(row(n));
global.fetch=async(url,opt)=>{
  const fields=opt.body.fields;
  if(url==='/api/documents/preview') {previewCalls++; return {ok:true,json:async()=>({success:true,preview:p})};}
  if(url==='/api/documents/preview-chunk') {
    chunkCalls.push(fields);
    const response=await nextChunk(Number(fields.chunk_number[0]));
    return {ok:response.success===true,json:async()=>response};
  }
  if(url==='/api/documents/suggest-chunk-association') {
    adviceCalls.push(fields);
    const response=await nextAdvice(Number(fields.chunk_number[0]));
    return {ok:response.success===true,json:async()=>response};
  }
  assert.equal(url,'/api/documents');
  saveCalls.push(fields);
  const result=await nextSave();
  return {ok:result.success===true,json:async()=>result};
};
const sourceFile=fs.readFileSync(process.env.ELYSIA_TEST_RENDERED_DASHBOARD||'project_guardian/ui_control_panel.py','utf8');
const start=sourceFile.indexOf('        window._documentPreviewQueue = [];');
const end=sourceFile.indexOf('        window.searchImportedDocuments = function()',start);
assert(start>=0&&end>start);
eval(sourceFile.slice(start,end));
async function open(preview=normal) {
  p=preview;
  const f={name:p.filename};
  await previewSelectedDocuments([f]);
  return _documentPreviewQueue[0];
}
function select(r,n) { r.index.value=String(n); r.index.fire('input'); }
function verify(r, expected) {
  assert.equal(r.text.textContent,expected.text);
  assert(r.status.textContent.includes(expected.chunk_id));
  assert(r.status.textContent.includes(expected.content_sha256));
  assert(r.status.textContent.includes('Read-only'));
}
function sent(item,index) {
  const fields=chunkCalls.at(-1);
  assert.deepEqual(fields,{file:[item.file],preview_sha256:[item.reviewedSha256],processing_version:[version],
    chunk_number:[String(index)],chunk_id:[item.reviewedSourceId+':'+version+':'+index],
    preview_chunk_count:[String(item.preview.chunk_count)]});
}
(async()=>{
  if(process.argv.includes('--route')){
    const fixture=JSON.parse(fs.readFileSync(0,'utf8'));
    const item=await open(fixture.preview);
    assert(item.chunkReview && item.review.approve.disabled,'approval enabled before exact inspection');
    const r=item.chunkReview;
    assert.equal(chunkCalls.length,0,'hidden chunk request');
    for(const result of fixture.genuine) {
      select(r,result.chunk.chunk_number+1);
      nextChunk=()=>result;
      await r.button.fire('click');
      sent(item,result.chunk.chunk_number); verify(r,result.chunk);
    }
    select(r,fixture.index+1);
    nextChunk=()=>fixture.result;
    await r.button.fire('click');
    sent(item,fixture.index); verify(r,fixture.result.chunk);
    assert.equal(adviceCalls.length,0);
    nextAdvice=()=>fixture.advice;
    await r.suggest.fire('click');
    assert(r.advisory.textContent.includes(fixture.advice.suggestion.evidence));
    assert.equal(adviceCalls.length,1);
    nextChunk=()=>({success:true,chunk:{...fixture.first.chunk,
      chunk_number:fixture.index,chunk_id:fixture.result.chunk.chunk_id}});
    await r.button.fire('click');
    assert.equal(r.text.textContent,'','actual first-window replay mislabeled as selected chunk');
    assert.match(r.status.textContent,/unavailable/);
    assert.equal(saveCalls.length,0); assert.equal(item.approval,undefined);
    console.log('PASS exact chunk preview (rendered route payload)');
    return;
  }
  let item=await open(), r=item.chunkReview;
  assert(r && item.review.approve.disabled,'approval enabled before exact inspection');
  assert.equal(chunkCalls.length,0);
  assert(r.suggest && r.suggest.disabled,'advice requires verified inspection');
  await r.suggest.fire('click');
  assert.equal(adviceCalls.length,0);
  assert(elements['document-preview'].textContent.includes(raw),'aggregate preview lost');
  select(r,2); await r.button.fire('click');
  sent(item,1); verify(r,row(1)); assert.equal(chunkCalls.length,1);
  assert.equal(adviceCalls.length,0);
  await r.suggest.fire('click');
  assert.match(r.advisory.textContent,/Advisory only/);
  assert.equal(adviceCalls.length,1);
  assert.deepEqual(adviceCalls[0],{...chunkCalls[0],
    chunk_start:[String(row(1).start)],chunk_end:[String(row(1).end)],
    content_sha256:[row(1).content_sha256],authorize_local_suggestion:['true']});
  const goodAdvice=adviceFor(row(1));
  for(const bad of [
    {...goodAdvice,chunk:adviceFor(row(0)).chunk},
    {...goodAdvice,chunk:{...goodAdvice.chunk,start:0}},
    {...goodAdvice,suggestion:{...goodAdvice.suggestion,evidence:'not in chunk'}},
    {...goodAdvice,suggestion:{...goodAdvice.suggestion,state:'selected_existing'}},
    {...goodAdvice,model:'unsafe model'}, {...goodAdvice,prompt_version:'other'}
  ]) {
    nextAdvice=()=>bad;
    await r.suggest.fire('click');
    assert.match(r.advisory.textContent,/unavailable/);
    assert.equal(item.approval,undefined);
    verify(r,row(1));
  }
  // Selection change, even back to the same index, discards late advice.
  let finishAdvice;
  nextAdvice=()=>new Promise(resolve=>{finishAdvice=resolve;});
  const advising=r.suggest.fire('click');
  await r.suggest.fire('click');
  select(r,1); select(r,2);
  finishAdvice(goodAdvice); await advising;
  assert.equal(r.advisory.textContent,'');
  assert(r.suggest.disabled);
  nextChunk=n=>({success:true,chunk:row(n)});
  await r.button.fire('click');
  verify(r,row(1));
  nextAdvice=n=>adviceFor(row(n));
  nextChunk=()=>({success:true,chunk:{...row(0),chunk_number:1,chunk_id:row(1).chunk_id}});
  await r.button.fire('click');
  assert.equal(r.text.textContent,'','first-window replay mislabeled as second chunk');
  assert.match(r.status.textContent,/unavailable/);
  // A different text with a freshly calculated digest must not pass even
  // when the selected offsets and identity are correct.
  nextChunk=()=>({success:true,chunk:{...row(1),text:row(0).text,content_sha256:row(0).content_sha256}});
  await r.button.fire('click');
  assert.equal(r.text.textContent,'');
  assert.match(r.status.textContent,/unavailable/);
  assert.equal(saveCalls.length,0); assert.equal(item.approval,undefined);
  for(const invalid of ['',0,-1,'01','1.5','1\n',4,'foo']) {
    const n=chunkCalls.length; select(r,invalid); await r.button.fire('click');
    assert.equal(chunkCalls.length,n); assert.equal(r.text.textContent,'');
  }
  for(const override of [
    {source_id:'wrong'},{preview_sha256:'0'.repeat(64)},{processing_version:'document-v2'},
    {chunk_number:'1'},{chunk_id:'wrong'},{chunk_count:4},{page:2},{start:-1},{start:1001},
    {end:1199},{text:'wrong'},{content_sha256:'0'.repeat(64)},{content_sha256:'abc'},
    {text:'X'.repeat(1200)},{text:42},{text:'<script>unsafe</script>'},
    {text:'\ud800'+'X'.repeat(1199),content_sha256:hash('\ud800'+'X'.repeat(1199))}
  ]) {
    nextChunk=n=>({success:true,chunk:{...row(n),...override}});
    select(r,2); await r.button.fire('click');
    assert.equal(r.text.textContent,''); assert.match(r.status.textContent,/unavailable/);
    assert(!r.status.textContent.includes('unsafe'),'unverified content exposed');
  }
  nextChunk=()=>({success:false,error:'private error detail'});
  await r.button.fire('click'); assert.equal(r.text.textContent,'');
  assert(!r.status.textContent.includes('private error detail'));
  nextChunk=n=>({success:true,chunk:row(n)});
  // Only deliberate click fetches; an older response cannot overwrite a newer choice.
  let resolveOld;
  nextChunk=()=>new Promise(resolve=>{resolveOld=resolve;});
  select(r,1); const pending=r.button.fire('click');
  const n=chunkCalls.length; await r.button.fire('click'); assert.equal(chunkCalls.length,n);
  select(r,3); nextChunk=i=>({success:true,chunk:row(i)});
  await r.button.fire('click'); verify(r,row(2));
  resolveOld({success:true,chunk:row(0)}); await pending; verify(r,row(2));
  // A reply can also become stale during asynchronous browser hash verification.
  let hashStarted, finishHash;
  const started = new Promise(resolve=>{hashStarted=resolve;});
  Object.defineProperty(global,'crypto',{configurable:true,value:{subtle:{digest:async(alg,bytes)=>{
    hashStarted(); await new Promise(resolve=>{finishHash=resolve;});
    return webcrypto.subtle.digest(alg,bytes);
  }}}});
  select(r,1);
  const hashing = r.button.fire('click'); await started;
  select(r,3);
  Object.defineProperty(global,'crypto',{configurable:true,value:webcrypto});
  await r.button.fire('click'); verify(r,row(2));
  finishHash(); await hashing; verify(r,row(2));
  // A valid response followed by context navigation cannot persist inspected text.
  elements['conversation-select'].value='other'; elements['conversation-select'].fire('change');
  assert.equal(r.text.textContent,''); assert.equal(r.status.textContent,'');
  elements['conversation-select'].value=''; elements['conversation-select'].fire('change');
  for(const action of ['switch','replace','save','failedSave']) {
    item=await open(); r=item.chunkReview; select(r,2);
    let finish;
    nextChunk=()=>new Promise(resolve=>{finish=resolve;});
    const inflight=r.button.fire('click');
    if(action==='switch') {
      setDocumentReviewConversation('other',true);
      setDocumentReviewConversation('conv-fixture',false);
      window._chatNavigationPending=false;
    } else if(action==='replace') {
      await open();
    } else {
      nextSave=()=>action==='save'?{success:true,document:{...p,status:'completed',duplicate:false}}:{success:false};
      await savePreviewedDocuments();
      const form=saveCalls.at(-1);
      assert.deepEqual(Object.keys(form).sort(),['file','preview_sha256']);
    }
    finish({success:true,chunk:row(1)}); await inflight;
    assert.equal(r.text.textContent,''); assert.equal(r.status.textContent,'','late output '+action);
  }
  nextSave=()=>({success:true,document:{...p,status:'completed',duplicate:false}});
  for(const override of [
    {chunk_preview_available:false},{chunk_preview_available:undefined},{chunk_preview_available:'true'},
    {file_type:'.pdf'},{chunk_count:1},{already_imported:true},{association_available:true},
    {chunk_settings:{...normal.chunk_settings,processing_version:'other'}},{char_count:undefined},
    {chunk_preview_manifest:undefined},{chunk_preview_manifest:null},{chunk_preview_manifest:[]},
    {chunk_preview_manifest:normal.chunk_preview_manifest.slice(0,2)},
    {chunk_preview_manifest:[...normal.chunk_preview_manifest,normal.chunk_preview_manifest[2]]},
    {chunk_preview_manifest:[normal.chunk_preview_manifest[1],normal.chunk_preview_manifest[0],normal.chunk_preview_manifest[2]]},
    ...[
      {start:0},{start:1001},{start:true},{end:2201},{content_sha256:'wrong'},
      {content_sha256:'A'.repeat(64)},{text:'unexpected'}
    ].map(override=>({chunk_preview_manifest:normal.chunk_preview_manifest.map((entry,i)=>i===1?{...entry,...override}:entry)}))
  ]) {
    const candidate=await open({...normal,...override});
    assert(!candidate.chunkReview,'ineligible preview exposed inspection');
  }
  for(const action of ['switch','replace','save','failedSave','reinspect']) {
    item=await open(); r=item.chunkReview; select(r,2);
    nextChunk=n=>({success:true,chunk:row(n)});
    await r.button.fire('click');
    let finish;
    nextAdvice=()=>new Promise(resolve=>{finish=resolve;});
    const inflight=r.suggest.fire('click');
    if(action==='switch') {
      setDocumentReviewConversation('other',true);
      setDocumentReviewConversation('conv-fixture',false);
      window._chatNavigationPending=false;
    } else if(action==='replace') {
      await open();
    } else if(action==='reinspect') {
      await r.button.fire('click');
    } else {
      nextSave=()=>action==='save'?{success:true,document:{...p,status:'completed',duplicate:false}}:{success:false};
      await savePreviewedDocuments();
      assert.deepEqual(Object.keys(saveCalls.at(-1)).sort(),['file','preview_sha256']);
    }
    finish(adviceFor(row(1))); await inflight;
    assert.equal(r.advisory.textContent,'','late advisory '+action);
  }
  nextSave=()=>({success:true,document:{...p,status:'completed',duplicate:false}});
  // Accepting advice puts it in the editable form. Only checking approval can
  // authorize a save, and a later edit needs fresh approval for that same chunk.
  item=await open(); r=item.chunkReview;
  select(r,2); await r.button.fire('click');
  assert.equal(item.review.approve.disabled,false);
  nextAdvice=i=>adviceFor(row(i));
  await r.suggest.fire('click'); await r.useAdvice.fire('click');
  assert.equal(item.review.concept.value,'test_concept');
  assert.equal(item.review.approve.checked,false);
  let saves=saveCalls.length;
  await savePreviewedDocuments();
  assert.equal(saveCalls.length,saves,'unapproved suggestion reached Save');
  item.review.approve.checked=true; item.review.approve.fire('change');
  item.review.aliases.value='approved phrase'; item.review.aliases.fire('input');
  assert.equal(item.review.approve.checked,false);
  await savePreviewedDocuments();
  assert.equal(saveCalls.length,saves,'edited approval reached Save without reapproval');
  item.review.approve.checked=true; item.review.approve.fire('change');
  await savePreviewedDocuments();
  assert.equal(saveCalls.length,saves+1);
  const {preview_sha256, text, ...selectedChunk}=row(1);
  assert.deepEqual(JSON.parse(saveCalls.at(-1).approved_document_association_v1[0]),{
    preview_sha256,
    links:[{concept:'test_concept',aliases:['approved phrase'],state:'selected_existing'}],
    selected_chunk:selectedChunk
  });
  assert.equal(_documentPreviewQueue.length,0);

  for(const change of ['selection','navigation']) {
    item=await open(); r=item.chunkReview; select(r,2);
    await r.button.fire('click');
    item.review.concept.value='manual_concept'; item.review.aliases.value='manual phrase';
    item.review.approve.checked=true; item.review.approve.fire('change');
    assert(item.approval,'manual approval must work without local advice');
    if(change==='selection') {
      select(r,1); select(r,2); await r.button.fire('click');
    } else {
      elements['conversation-select'].value='other'; elements['conversation-select'].fire('change');
      elements['conversation-select'].value=''; elements['conversation-select'].fire('change');
    }
    assert.equal(item.review.approve.checked,false);
    saves=saveCalls.length;
    await savePreviewedDocuments();
    assert.equal(saveCalls.length,saves,'stale approval reached Save after '+change);
    item.review.clear.fire('click');
    await savePreviewedDocuments();
    assert.deepEqual(Object.keys(saveCalls.at(-1)).sort(),['file','preview_sha256']);
  }
  // Ordinary untagged save does not carry chunk fields, even after inspection.
  item=await open(); r=item.chunkReview; nextChunk=i=>({success:true,chunk:row(i)});
  select(r,3); await r.button.fire('click'); verify(r,row(2));
  await savePreviewedDocuments();
  assert.deepEqual(Object.keys(saveCalls.at(-1)).sort(),['file','preview_sha256']);
  assert.equal(_documentPreviewQueue.length,0);
  console.log('PASS exact chunk preview');
})().catch(err=>{console.error(err);process.exit(1);});
