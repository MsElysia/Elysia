const fs = require('fs');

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
global.FormData = class { append(key, value) { if (key === 'file') this.file = value; } };
global.restrictedUploadHeaders = () => ({});
window.refreshDocumentLibrary = () => {};

let calls = [];
let saveHandler;
global.fetch = (url, options) => {
  if (url !== '/api/documents') throw Error('unexpected ' + url);
  const file = options.body.file;
  calls.push(file.name);
  return saveHandler(file);
};
const response = (file, {ok = true, duplicate = false, error = 'rejected'} = {}) => Promise.resolve({
  ok,
  status: ok ? 200 : 503,
  json: async () => ok
    ? {success: true, document: {duplicate, source_id: 'src-' + file.name, chunk_count: 1}}
    : {success: false, error},
});

const source = fs.readFileSync('project_guardian/ui_control_panel.py', 'utf8');
const start = source.indexOf('        window._documentPreviewQueue = [];');
const end = source.indexOf('        window.searchImportedDocuments = function()', start);
if (start < 0 || end < 0) throw Error('embedded document queue code not found');
eval(source.slice(start, end));

const names = () => _documentPreviewQueue.map(item => item.file.name);
const reset = fileNames => {
  _documentPreviewGeneration += 1;
  const generation = _documentPreviewGeneration;
  _documentPreviewQueue = fileNames.map(name => ({file: {name}, preview: {}, generation}));
  _documentImportBusy = false;
  _cancelDocumentQueue = false;
  elements['document-import-button'].disabled = false;
  elements['document-files'].disabled = false;
  elements['document-import-status'].textContent = '';
  calls = [];
};

(async () => {
  reset(['A.txt', 'B.txt', 'C.txt']);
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

  reset(['duplicate.txt']);
  saveHandler = file => response(file, {duplicate: true});
  await savePreviewedDocuments();
  assert(names().length === 0, 'successful duplicate retained');

  reset(['A.txt', 'B.txt', 'C.txt']);
  let releaseA;
  saveHandler = file => file.name === 'A.txt'
    ? new Promise(resolve => { releaseA = () => resolve({ok: true, status: 200, json: async () => ({success: true, document: {duplicate: false, source_id: 'src-A', chunk_count: 1}})}); })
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

  reset(['old-A.txt', 'old-B.txt']);
  let releaseOld;
  saveHandler = () => new Promise(resolve => { releaseOld = () => resolve({ok: true, status: 200, json: async () => ({success: true, document: {duplicate: false, source_id: 'old', chunk_count: 1}})}); });
  const oldSave = savePreviewedDocuments();
  invalidateDocumentPreviewSelection('changed');
  releaseOld();
  await oldSave;
  assert(JSON.stringify(calls) === '["old-A.txt"]', 'selection change allowed later write ' + JSON.stringify(calls));
  assert(names().length === 0, 'stale selection revived ' + JSON.stringify(names()));
  assert(elements['document-import-button'].disabled, 'stale generation enabled Save');
  console.log('PASS save queue recovery');
})().catch(error => {
  console.error(error.message);
  process.exit(1);
});
