const fs = require('fs');
const assert = require('assert');
const crypto = require('crypto');
global.window = global;
class Element {
  constructor(tag) { this.tagName=tag; this.children=[]; this.events={}; this.value=''; this.checked=false; this.disabled=false; this._text=''; }
  set textContent(value) { this._text=value; this.children=[]; }
  get textContent() { return this._text; }
  appendChild(child) { this.children.push(child); child.parent=this; return child; }
  remove() { if (this.parent) this.parent.children=this.parent.children.filter(x=>x!==this); }
  addEventListener(name, fn) { this.events[name]=fn; }
  fire(name) { if (this.events[name]) this.events[name](); }
}
const elements = Object.fromEntries(['document-files','document-import-button','document-preview-button','document-import-status','document-preview','document-association-reviews','conversation-select'].map(id=>[id,new Element(id)]));
elements['document-files'].files=[];
global.document={getElementById:id=>elements[id]||null,createElement:tag=>new Element(tag)};
global.FormData=class { constructor(){this.fields={};} append(key,value){(this.fields[key]||(this.fields[key]=[])).push(value);} };
global.restrictedUploadHeaders=()=>({'X-Elysia-Identity':'dashboard-operator','X-Elysia-Token':'offline'});
window.refreshDocumentLibrary=()=>{};
window._activeConversationId='conv-fixture';
const file=(name,text)=>({name,text});
const A=file('decision.txt','Vendor selected recycled cork insulation.');
const B=file('other.txt','A different plain document.');
const C=file('ordinary.txt','A shared ordinary document.');
const previewFor=f=>{
  const sha=crypto.createHash('sha256').update(f.text).digest('hex');
  return {filename:f.name,sha256:sha,source_id:'doc_'+sha,file_type:'.txt',chunk_count:1,page_count:1,preview_text:f.text,association_available:true};
};
const receiptFor=f=>({...previewFor(f),status:'completed',duplicate:false});
const saved=f=>({success:true,document:receiptFor(f)});
let previews={};
let calls=[];
let saveHandler=saved;
global.fetch=async (url, options)=>{
  const {fields}=options.body; const f=fields.file[0];
  if(url==='/api/documents/preview') return {ok:true,json:async()=>({success:true,preview:previews[f.name]||previewFor(f)})};
  assert.equal(url,'/api/documents');
  assert.deepEqual(fields.preview_sha256,[previewFor(f).sha256]);
  calls.push({file:f,preview_sha256:fields.preview_sha256[0],approval:(fields.approved_document_association_v1||[])[0]||null,headers:options.headers});
  const data=await saveHandler(f);
  return {ok:data.success,status:data.success?200:400,json:async()=>data};
};
const source=fs.readFileSync('project_guardian/ui_control_panel.py','utf8');
eval(source.slice(source.indexOf('        window._documentPreviewQueue = [];'),source.indexOf('        window.searchImportedDocuments = function()')));
// Exercise the real navigation-start/finish wrapper, not a simulated ID change.
eval(source.slice(source.indexOf('        window._beginChatNavigation = function()'),
                  source.indexOf('        window.startNewConversation = function()')));
const review=(item,concept='#insulation_choice',aliases='thermal barrier')=>{
  if(!item.review) return false; // baseline: no association UI exists
  item.review.concept.value=concept; item.review.concept.fire('input');
  item.review.aliases.value=aliases; item.review.aliases.fire('input');
  item.review.approve.checked=true; item.review.approve.fire('change');
  return true;
};
const approval=call=>JSON.parse(call.approval);
(async()=>{
  if(process.argv.includes('--emit-navigation')){
    previews=JSON.parse(fs.readFileSync(0,'utf8'));
    await previewSelectedDocuments([A]); const item=_documentPreviewQueue[0]; review(item);
    const nav=_beginChatNavigation();
    await savePreviewedDocuments(); const pendingCalls=calls.length;
    nav.finish();
    await savePreviewedDocuments(); const settledCalls=calls.length;
    review(item); await savePreviewedDocuments();
    console.log(JSON.stringify({pendingCalls,settledCalls,calls}));
    return;
  }
  if(process.argv.includes('--emit')){
    previews=JSON.parse(fs.readFileSync(0,'utf8'));
    await previewSelectedDocuments([A]);
    review(_documentPreviewQueue[0]);
    await savePreviewedDocuments();
    console.log(JSON.stringify(calls));
    return;
  }
  await previewSelectedDocuments([A,B]);
  const hasReview=review(_documentPreviewQueue[0]);
  await savePreviewedDocuments();
  assert(hasReview,'normal preview has no explicit association control');
  assert.equal(calls.length,2);
  assert.deepEqual(approval(calls[0]),{preview_sha256:previewFor(A).sha256,links:[{concept:'#insulation_choice',aliases:['thermal barrier'],state:'selected_existing'}]});
  assert.equal(calls[1].approval,null,'batch approval leaked');
  // Draft edits invalidate approval; saving cannot silently drop the draft.
  calls=[]; await previewSelectedDocuments([A]); review(_documentPreviewQueue[0]);
  let item=_documentPreviewQueue[0];
  item.review.aliases.value='changed phrase'; item.review.aliases.fire('input');
  await savePreviewedDocuments(); assert.equal(calls.length,0);
  item.review.clear.fire('click'); await savePreviewedDocuments();
  assert.equal(calls[0].approval,null);
  // Selection change, then conversation away and back, must not resurrect approval.
  calls=[]; await previewSelectedDocuments([A]); review(_documentPreviewQueue[0]);
  invalidateDocumentPreviewSelection('changed'); await savePreviewedDocuments(); assert.equal(calls.length,0);
  await previewSelectedDocuments([A]); review(_documentPreviewQueue[0]);
  setDocumentReviewConversation('other'); setDocumentReviewConversation('conv-fixture');
  await savePreviewedDocuments(); assert.equal(calls.length,0);
  item=_documentPreviewQueue[0]; review(item); elements['conversation-select'].value='different';
  elements['conversation-select'].fire('change'); await savePreviewedDocuments(); assert.equal(calls.length,0);
  elements['conversation-select'].value=''; review(item);
  // A failed save retains exactly its own approval; untagged batch item is removed.
  saveHandler=f=>f.name===A.name?{success:false,error:'retry'}:saved(f);
  await savePreviewedDocuments(); assert.equal(calls.length,1); const retained=calls[0].approval;
  assert.equal(_documentPreviewQueue.length,1);
  calls=[]; saveHandler=saved;
  await savePreviewedDocuments(); assert.equal(calls[0].approval,retained);
  // Cancel during one write, do not issue remaining requests; retry preserved review.
  await previewSelectedDocuments([A,B]); review(_documentPreviewQueue[0]); review(_documentPreviewQueue[1], 'other_choice','other phrase');
  calls=[]; let release; saveHandler=()=>new Promise(resolve=>{release=resolve;});
  const saving=savePreviewedDocuments(); _cancelDocumentQueue=true;
  release(saved(A)); await saving;
  assert.equal(calls.length,1); assert.equal(_documentPreviewQueue.length,1);
  calls=[]; saveHandler=saved; await savePreviewedDocuments();
  assert.equal(approval(calls[0]).links[0].concept,'other_choice');
  // Same-ID navigation starts before the new conversation resolves.
  calls=[]; await previewSelectedDocuments([A,B]); item=_documentPreviewQueue[0]; review(item);
  const nav=_beginChatNavigation();
  assert.equal(item.approval,null,'same-ID navigation retained approval');
  assert(!item.review.approve.checked);
  assert.equal(item.review.concept.value,'#insulation_choice');
  review(item); assert.equal(item.approval,null,'pending navigation accepted approval');
  assert.throws(()=>documentAssociationFormValue(item),/approve|navigation/i);
  await savePreviewedDocuments();
  assert.deepEqual(calls.map(c=>c.file.name),[B.name],'pending tagged send or ordinary import blocked');
  assert.equal(calls[0].approval,null);
  assert.equal(_documentPreviewQueue[0],item);
  nav.finish();
  calls=[]; await savePreviewedDocuments(); assert.equal(calls.length,0,'same-ID settle revived approval');
  review(item); await savePreviewedDocuments(); assert.equal(calls.length,1);
  assert.deepEqual(approval(calls[0]),{preview_sha256:previewFor(A).sha256,links:[{concept:'#insulation_choice',aliases:['thermal barrier'],state:'selected_existing'}]});

  // A direct pending-state change (without an ID change) also refuses serialization.
  calls=[]; await previewSelectedDocuments([A]); item=_documentPreviewQueue[0]; review(item);
  _chatNavigationPending=true;
  assert.throws(()=>documentAssociationFormValue(item),/approve|navigation/i);
  _chatNavigationPending=false;
  await savePreviewedDocuments(); assert.equal(calls.length,0);
  const away=_beginChatNavigation(); setDocumentReviewConversation('other'); away.finish();
  const back=_beginChatNavigation(); setDocumentReviewConversation('conv-fixture'); back.finish();
  await savePreviewedDocuments(); assert.equal(calls.length,0);
  item.review.clear.fire('click'); await savePreviewedDocuments();
  assert.equal(calls.length,1); assert.equal(calls[0].approval,null);

  // An already-dispatched tagged request may complete; remaining tagged drafts
  // must not send, even though the ordinary shared import is still usable.
  calls=[]; await previewSelectedDocuments([A,B,C]); review(_documentPreviewQueue[0]); review(_documentPreviewQueue[1]);
  let releaseFirst; saveHandler=f=>f===A ? new Promise(resolve=>{releaseFirst=resolve;}) : saved(f);
  const inFlight=savePreviewedDocuments();
  assert.equal(calls.length,1);
  const pendingNav=_beginChatNavigation();
  releaseFirst(saved(A)); await inFlight;
  assert.deepEqual(calls.map(c=>c.file.name),[A.name,C.name]);
  assert(calls[0].approval); assert.equal(calls[1].approval,null);
  assert.deepEqual(_documentPreviewQueue.map(i=>i.file.name),[B.name]);
  assert.equal(_documentPreviewQueue[0].approval,null);
  pendingNav.finish();
  calls=[]; await savePreviewedDocuments(); assert.equal(calls.length,0);
  review(_documentPreviewQueue[0]); await savePreviewedDocuments(); assert.equal(calls.length,1); assert(calls[0].approval);
  saveHandler=saved;
  // Already-completed, unsupported or digest-inconsistent preview cannot be tagged.
  for(const override of [{already_imported:true},{association_available:false},{file_type:'.pdf'},{chunk_count:2}]){
    previews[A.name]={...previewFor(A),...override}; calls=[];
    await previewSelectedDocuments([A]); assert(!_documentPreviewQueue[0].review);
    await savePreviewedDocuments(); assert.equal(calls[0].approval,null);
  }
  previews[A.name]={...previewFor(A),source_id:'wrong'}; calls=[];
  await previewSelectedDocuments([A]); assert.equal(_documentPreviewQueue.length,0);
  await savePreviewedDocuments(); assert.equal(calls.length,0);
  delete previews[A.name]; await previewSelectedDocuments([A]); review(_documentPreviewQueue[0]);
  saveHandler=()=>saved(B); await savePreviewedDocuments(); assert.equal(_documentPreviewQueue.length,1);
  const wrongReceiptApproval=calls[0].approval; assert(wrongReceiptApproval);
  saveHandler=saved; await savePreviewedDocuments(); assert.equal(calls[1].approval,wrongReceiptApproval);
  console.log('PASS explicit association form, edit/selection/conversation fences, retry/cancel and eligibility');
})().catch(err=>{console.error(err);process.exit(1);});
