const fs = require('fs');
const crypto = require('crypto');

const assert = (value, message) => { if (!value) throw Error(message); };
global.window = global;
const elements = {
  'document-files': {files: [], disabled: false, addEventListener: (name, fn) => { global.changeHandler = fn; }},
  'document-import-button': {disabled: true},
  'document-preview-button': {disabled: false},
  'document-import-status': {textContent: ''},
  'document-preview': {textContent: ''},
};
global.document = {getElementById: id => elements[id] || {}};
global.FormData = class { append(key, value) { if (key === 'file') this.file = value; else (this[key] ||= []).push(value); } };
global.restrictedUploadHeaders = () => ({});
let refreshes = 0;
window.refreshDocumentLibrary = () => { refreshes++; };

let calls = [];
let hashes = [];
let saveHandler;
let previewHandler;
global.fetch = (url, options) => {
  if (url === '/api/documents/preview') return previewHandler(options.body.file);
  if (url !== '/api/documents') throw Error('unexpected ' + url);
  const file = options.body.file;
  calls.push(file.name); hashes.push(options.body.preview_sha256);
  return saveHandler(file);
};
const previewFor = file => {
  const sha256 = crypto.createHash('sha256').update(file.name + ' synthetic contents').digest('hex');
  return {filename:file.name,sha256,source_id:'doc_'+sha256,chunk_count:1,page_count:1};
};
const receiptFor = (file, duplicate=false) => ({...previewFor(file),status:'completed',duplicate});
const previewResponse = file => Promise.resolve({ok:true,json:async()=>({success:true,preview:previewFor(file)})});
const response = (file, {ok = true, duplicate = false, error = 'rejected'} = {}) => Promise.resolve({
  ok,
  status: ok ? 200 : 503,
  json: async () => ok
    ? {success: true, document: receiptFor(file, duplicate)}
    : {success: false, error},
});

const source = fs.readFileSync(process.env.ELYSIA_TEST_RENDERED_DASHBOARD || 'project_guardian/ui_control_panel.py', 'utf8');
const start = source.indexOf('        window._documentPreviewQueue = [];');
const end = source.indexOf('        window.searchImportedDocuments = function()', start);
if (start < 0 || end < 0) throw Error('embedded document queue code not found');
eval(source.slice(start, end));

const names = () => _documentPreviewQueue.map(item => item.file.name);
const reset = async fileNames => {
  previewHandler = previewResponse;
  await previewSelectedDocuments(fileNames.map(name=>({name})));
  calls = []; hashes = []; refreshes = 0;
};

(async () => {
  // A structurally plausible completed receipt belonging to B cannot clear A.
  await reset(['A.txt']);
  saveHandler = () => response({name:'B.txt'});
  await savePreviewedDocuments();
  assert(names().join() === 'A.txt', 'wrong-source receipt removed reviewed item');
  assert(hashes.length===1 && JSON.stringify(hashes[0])===JSON.stringify([previewFor({name:'A.txt'}).sha256]), 'Save did not bind reviewed digest exactly once');
  assert(refreshes===1 && /unconfirmed/i.test(elements['document-import-status'].textContent), 'unconfirmed import needs refresh and truthful status');
  for (const override of [
    {sha256:undefined},{source_id:undefined},{source_id:'doc_'+'0'.repeat(64)},
    {sha256:'0'.repeat(64)},{status:undefined},{status:'processing'},
    {duplicate:undefined},{duplicate:'false'},{chunk_count:undefined},
    {chunk_count:0},{chunk_count:-1},{chunk_count:1.5},{chunk_count:true},{chunk_count:20001}
  ]) {
    await reset(['A.txt']);
    saveHandler = file=>Promise.resolve({ok:true,json:async()=>({success:true,document:{...receiptFor(file),...override}})});
    await savePreviewedDocuments();
    assert(names().join()==='A.txt' && refreshes===1, 'invalid receipt cleared queue: '+JSON.stringify(override));
    assert(!/ Saved | Already indexed /.test(elements['document-import-status'].textContent), 'false success shown');
  }
  for (const handler of [
    file=>Promise.resolve({ok:false,json:async()=>({success:true,document:receiptFor(file)})}),
    file=>Promise.resolve({ok:true,json:async()=>({success:'true',document:receiptFor(file)})}),
    ()=>Promise.resolve({ok:true,json:async()=>{throw Error('invalid JSON')}}),
    ()=>Promise.reject(Error('network'))
  ]) {
    await reset(['A.txt']); saveHandler=handler; await savePreviewedDocuments();
    assert(names().join()==='A.txt' && refreshes===1, 'unconfirmed response cleared queue');
  }
  for (const override of [{sha256:undefined},{sha256:'A'.repeat(64)},{sha256:'a'.repeat(64)+'\n'}, {source_id:'wrong'},{chunk_count:0},{page_count:0}]) {
    previewHandler=file=>Promise.resolve({ok:true,json:async()=>({success:true,preview:{...previewFor(file),...override}})});
    await previewSelectedDocuments([{name:'A.txt'}]);
    assert(names().length===0 && elements['document-import-button'].disabled, 'invalid preview admitted');
  }
  await reset(['A.txt']); saveHandler=file=>Promise.resolve({ok:true,json:async()=>({success:true,document:{...receiptFor(file,true),filename:'alias.txt'}})});
  await savePreviewedDocuments(); assert(names().length===0,'valid duplicate alias retained');
  await reset(['A.txt', 'B.txt', 'C.txt']);
  saveHandler = file => response(file, {ok: file.name !== 'B.txt'});
  await savePreviewedDocuments();
  assert(JSON.stringify(calls) === '["A.txt","B.txt","C.txt"]', 'partial calls ' + JSON.stringify(calls));
  assert(JSON.stringify(names()) === '["B.txt"]', 'failed item not retained ' + JSON.stringify(names()));
  assert(!elements['document-import-button'].disabled, 'retry disabled after partial failure');
  calls = [];
  saveHandler = file => response(file);
  await savePreviewedDocuments();
  assert(JSON.stringify(calls) === '["B.txt"]', 'retry resent completed items ' + JSON.stringify(calls));
  assert(names().length === 0 && elements['document-import-button'].disabled, 'completed retry not cleared');

  await reset(['duplicate.txt']);
  saveHandler = file => response(file, {duplicate: true});
  await savePreviewedDocuments();
  assert(names().length === 0, 'successful duplicate retained');

  await reset(['A.txt', 'B.txt', 'C.txt']);
  let releaseA;
  saveHandler = file => file.name === 'A.txt'
    ? new Promise(resolve => { releaseA = () => resolve({ok: true, status: 200, json: async () => ({success: true, document: receiptFor(file)})}); })
    : response(file);
  const first = savePreviewedDocuments();
  await savePreviewedDocuments();
  assert(JSON.stringify(calls) === '["A.txt"]', 'double click started another write');
  _cancelDocumentQueue = true;
  releaseA();
  await first;
  assert(JSON.stringify(calls) === '["A.txt"]', 'write started after cancel ' + JSON.stringify(calls));
  assert(JSON.stringify(names()) === '["B.txt","C.txt"]', 'cancel remainder lost ' + JSON.stringify(names()));
  assert(!elements['document-import-button'].disabled, 'retry disabled after cancel');
  calls = [];
  saveHandler = file => response(file);
  await savePreviewedDocuments();
  assert(JSON.stringify(calls) === '["B.txt","C.txt"]', 'cancel retry wrong ' + JSON.stringify(calls));

  await reset(['old-A.txt', 'old-B.txt']);
  let releaseOld;
  saveHandler = () => new Promise(resolve => { releaseOld = () => resolve({ok: true, status: 200, json: async () => ({success: true, document: receiptFor({name:'old-A.txt'})})}); });
  const oldSave = savePreviewedDocuments();
  invalidateDocumentPreviewSelection('changed');
  releaseOld();
  await oldSave;
  assert(JSON.stringify(calls) === '["old-A.txt"]', 'selection change allowed later write ' + JSON.stringify(calls));
  assert(names().length === 0, 'stale selection revived ' + JSON.stringify(names()));
  assert(elements['document-import-button'].disabled, 'stale generation enabled Save');
  // Delayed responses for a superseded file selection must not append
  // receipt/error/cancel messages to the current selection message.
  for (const outcome of ['success','failure','malformed']) {
    await reset(['stale.txt','remaining.txt']);
    let release;
    saveHandler = () => new Promise(resolve => { release=resolve; });
    const saving=savePreviewedDocuments();
    invalidateDocumentPreviewSelection('New selection awaiting preview');
    release(outcome==='success' ? await response({name:'stale.txt'}) :
      outcome==='failure' ? await response({name:'stale.txt'},{ok:false}) :
      {ok:true,json:async()=>{throw Error('bad JSON');}});
    await saving;
    assert(elements['document-import-status'].textContent==='New selection awaiting preview', 'stale save status '+outcome+': '+elements['document-import-status'].textContent);
    assert(names().length===0 && elements['document-import-button'].disabled,'stale save revived selection');
    assert(JSON.stringify(calls)==='["stale.txt"]','stale save sent more items');
    assert(!elements['document-files'].disabled,'file input remained locked');
    assert(refreshes===1,'stale dispatched response did not refresh global library');
  }
  for (const outcome of ['success','failure','malformed']) {
    let release;
    previewHandler=()=>new Promise(resolve=>{release=resolve;});
    const previewing=previewSelectedDocuments([{name:'old-preview.txt'},{name:'remaining.txt'}]);
    invalidateDocumentPreviewSelection('New selection awaiting extraction');
    release(outcome==='success' ? {ok:true,json:async()=>({success:true,preview:{filename:'old-preview.txt',chunk_count:1}})} :
      outcome==='failure' ? {ok:false,json:async()=>({success:false,error:'old error'})} :
      {ok:true,json:async()=>{throw Error('bad JSON');}});
    await previewing;
    assert(elements['document-import-status'].textContent==='New selection awaiting extraction','stale preview status '+outcome);
    assert(names().length===0 && elements['document-import-button'].disabled,'stale preview revived queue');
    assert(!elements['document-preview-button'].disabled,'preview remained locked');
  }
  // A malformed current response is a failure, not an import receipt or preview.
  await reset(['bad-receipt.txt']);
  saveHandler=()=>Promise.resolve({ok:true,json:async()=>({success:true,document:{}})});
  await savePreviewedDocuments();
  assert(JSON.stringify(names())==='["bad-receipt.txt"]','malformed receipt removed item');
  assert(!elements['document-import-button'].disabled,'malformed receipt lost retry');
  previewHandler=()=>Promise.resolve({ok:true,json:async()=>({success:true,preview:{}})});
  await previewSelectedDocuments([{name:'bad-preview.txt'}]);
  assert(names().length===0 && elements['document-import-button'].disabled,'malformed preview enabled save');
  console.log('PASS save queue recovery');
})().catch(error => {
  console.error(error.message);
  process.exit(1);
});
