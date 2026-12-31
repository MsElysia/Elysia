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
const listeners = {};
let focused;
function element(id, active = false) {
  const classes = new Set(active ? ['active'] : []);
  const attrs = {};
  return elements[id] = {value:'', textContent:'', classList:{
    add: c => classes.add(c), remove: c => classes.delete(c), contains: c => classes.has(c)
  }, getAttribute(name) { return attrs[name] ?? null; },
  setAttribute(name, value) { attrs[name] = value; }, removeAttribute(name) { delete attrs[name]; },
  focus() { focused = id; }, addEventListener(name, fn) { listeners[id+':'+name] = fn; }};
}
const tabs = [element('chat-tab', true), element('documents-tab')];
const panels = [element('chat', true), element('documents')];
tabs.forEach((tab, index) => {
  tab.classList.add('tab');
  tab.setAttribute('aria-controls', ['chat', 'documents'][index]);
});
panels.forEach(panel => panel.classList.add('tab-content'));
tabs[0].setAttribute('aria-current', 'page');
element('advanced-navigation').contains = () => false;
element('advanced-current-section');

element('chat-document-drop-zone'); element('document-drop-zone');
element('document-handoff-status'); element('document-intake-heading');
element('api-chat-message').value = 'unsent synthetic question';
element('conversation-select').value = 'A';
element('local-coordination-mode').value = 'facts';
element('allow-labor-calculator').checked = true;
element('allow-documents-search').checked = true;
element('documents-search-folder').value = 'fixture';
elements['document-files'].focus = () => { focused = 'document-files'; };
Object.defineProperty(elements['document-files'], 'value', {set(v) {
  if (v === '') this.files = [];
}});
global.document = {
  getElementById: id => elements[id] || {},
  querySelectorAll: selector => selector === '.tab' ? tabs : selector === '.tab-content' ? panels : [],
  addEventListener(name, fn) { listeners['document:'+name] = fn; }
};
global.FormData = class { append(key, value) { if (key === 'file') this.file = value; else (this[key] ||= []).push(value); } };
global.restrictedUploadHeaders = () => ({});
let refreshes = 0;
window.refreshDocumentLibrary = () => { refreshes++; };

let calls = [], previewCalls = [];
let hashes = [];
let saveHandler;
let previewHandler;
let suggestHandler, savedFields;
const suggestCalls = [];
global.fetch = (url, options) => {
  if (url === '/api/documents/preview') { previewCalls.push(options.body.file.name); return previewHandler(options.body.file); }
  if (url === '/api/documents/suggest-association') {
    suggestCalls.push(options);
    return suggestHandler(options.body.file);
  }
  if (url !== '/api/documents') throw Error('unexpected ' + url);
  savedFields = options.body;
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
  if (process.argv.includes('--suggestion-route')) {
    // Consume the actual authenticated Flask JSON and rendered queue script.
    // All model/file/save requests here remain intercepted synthetic fixtures.
    const fixture = JSON.parse(fs.readFileSync(0, 'utf8'));
    elements['document-association-reviews'] = reviewElement();
    document.createElement = reviewElement;
    previewHandler = () => Promise.resolve({ok:true,json:async()=>({success:true,preview:fixture.preview})});
    suggestHandler = () => Promise.resolve({ok:true,json:async()=>fixture.result});
    await previewSelectedDocuments([{name:fixture.preview.filename}]);
    const item = _documentPreviewQueue[0], r = item.review;
    await r.suggest.fire('click');
    assert(r.proposal.textContent.includes('Reported model: '+fixture.result.model) &&
      r.proposal.textContent.includes('Prompt version: '+fixture.result.prompt_version) &&
      !r.useSuggestion.hidden && !item.approval && !r.approve.checked, 'actual route provenance not shown');
    r.useSuggestion.fire('click');
    assert(!r.proposal.textContent && !item.approval && !r.approve.checked, 'applied draft falsely attributed or approved');
    r.aliases.value = 'operator phrase'; r.aliases.fire('input');
    r.approve.checked = true; r.approve.fire('change');
    const payload = JSON.parse(documentAssociationFormValue(item));
    assert(JSON.stringify(payload)===JSON.stringify({preview_sha256:fixture.preview.sha256,
      links:[{concept:fixture.result.suggestion.concept,aliases:['operator phrase'],state:'selected_existing'}]}),
      'provenance or unapproved model wording entered save contract');
    assert(!r.proposal.textContent && !calls.length && suggestCalls.length===1, 'unexpected provenance or save request');
    console.log('PASS actual route and rendered advisory provenance');
    return;
  }
  // Exercise the handlers actually registered by the rendered dashboard.
  assert(source.includes('id="chat-document-drop-zone"'), 'BASELINE_RED: Chat has no file drop target');
  assert(source.includes('onclick="openDocumentIntakeFromChat()"'), 'keyboard handoff missing');
  assert(source.includes('onclick="returnToChatFromDocumentIntake()"'), 'explicit return missing');
  const showStart = source.indexOf('        window.showTab =');
  const showEnd = source.indexOf('        const socket =', showStart);
  eval(source.slice(showStart, showEnd));
  const registration = source.slice(source.indexOf('        // Initialize on page load'),
    source.indexOf('                window.refreshDocumentLibrary();', source.indexOf('        // Initialize on page load')));
  assert(registration.includes('window.bindDocumentDropTargets();'), 'drop binding missing at page initialization');
  window.bindDocumentDropTargets();
  window._activeConversationId = 'A';
  previewHandler = previewResponse;
  saveHandler = file => response(file);
  const file = name => ({name});
  const drop = (zone, files, types = ['Files'], kind = 'drop') => {
    let prevented = false;
    const fn = listeners[zone+':'+kind];
    assert(fn, 'missing handler: '+zone+':'+kind);
    const pending = fn({dataTransfer:{files,types},preventDefault(){prevented=true;}});
    return {prevented, pending};
  };
  const chatPreserved = () => {
    assert(window._activeConversationId === 'A' && elements['conversation-select'].value === 'A', 'conversation changed');
    assert(elements['api-chat-message'].value === 'unsent synthetic question', 'draft lost');
    assert(elements['local-coordination-mode'].value === 'facts' && elements['allow-labor-calculator'].checked &&
      elements['allow-documents-search'].checked && elements['documents-search-folder'].value === 'fixture', 'one-turn controls lost');
  };
  const chatActive = () => panels[0].classList.contains('active') && tabs[0].classList.contains('active') &&
    tabs[0].getAttribute('aria-current') === 'page' && !tabs[1].getAttribute('aria-current');
  const memoryActive = () => panels[1].classList.contains('active') && tabs[1].classList.contains('active') &&
    tabs[1].getAttribute('aria-current') === 'page' && !tabs[0].getAttribute('aria-current');
  assert(!drop('chat-document-drop-zone', [], ['text/plain']).prevented && chatActive(), 'non-file drop intercepted');
  assert(drop('chat-document-drop-zone', [], ['Files'], 'dragover').prevented, 'file dragover default not prevented');
  assert(drop('chat-document-drop-zone', [], ['Files']).prevented && chatActive(), 'empty file drop navigated');
  const beforeDropRefresh = refreshes;
  const accept = drop('chat-document-drop-zone', [file('chat-A.txt'),file('chat-B.txt')]);
  assert(accept.prevented && memoryActive() && focused === 'document-intake-heading', 'Chat drop did not open existing review');
  assert(refreshes === beforeDropRefresh + 1, 'Chat drop must refresh the library exactly once');
  await accept.pending;
  assert(previewCalls.join() === 'chat-A.txt,chat-B.txt' && names().join() === 'chat-A.txt,chat-B.txt' && !calls.length, 'not exactly one preview per dropped file, or automatic save');
  chatPreserved();
  returnToChatFromDocumentIntake();
  assert(chatActive() && focused === 'api-chat-message', 'return to Chat did not focus draft');
  assert(refreshes === beforeDropRefresh + 1, 'return to Chat unexpectedly refreshed library');
  chatPreserved();
  const repeated = drop('chat-document-drop-zone', [file('replacement.txt')]);
  await repeated.pending;
  assert(repeated.prevented && memoryActive() && names().join() === 'chat-A.txt,chat-B.txt' &&
    previewCalls.length === 2 && /review|selection/i.test(elements['document-handoff-status'].textContent), 'pending review replaced without explicit selection');
  let finishSave;
  saveHandler = f => f.name === 'chat-A.txt' ? new Promise(r => { finishSave = r; }) : response(f);
  const saving = savePreviewedDocuments();
  returnToChatFromDocumentIntake();
  await drop('chat-document-drop-zone', [file('while-saving.txt')]).pending;
  assert(memoryActive() && /progress/i.test(elements['document-handoff-status'].textContent), 'busy save not communicated');
  returnToChatFromDocumentIntake();
  finishSave(await response(file('chat-A.txt')));
  await saving;
  assert(chatActive() && names().length === 0 && calls.join() === 'chat-A.txt,chat-B.txt', 'late save navigated or changed shared queue');
  chatPreserved();
  assert(drop('document', [file('outside.txt')]).prevented, 'outside file drop could trigger browser navigation');
  const legacy = drop('document-drop-zone', [file('legacy.txt')]);
  await legacy.pending;
  assert(names().join() === 'legacy.txt' && previewCalls.at(-1) === 'legacy.txt', 'legacy drop failed');
  await savePreviewedDocuments();
  openDocumentIntakeFromChat();
  assert(memoryActive() && focused === 'document-files', 'keyboard Add to Memory path did not focus chooser');
  const input = elements['document-files'];
  input.files = [file('chosen.txt')]; changeHandler();
  const rejected = drop('document-drop-zone', [file('other.txt')]);
  await rejected.pending;
  assert(input.files[0].name === 'chosen.txt' && /selection/i.test(elements['document-handoff-status'].textContent), 'unpreviewed chooser selection replaced');
  let finishPreview;
  previewHandler = () => new Promise(r => { finishPreview = r; });
  const previewing = previewSelectedDocuments();
  returnToChatFromDocumentIntake();
  await drop('chat-document-drop-zone', [file('busy.txt')]).pending;
  assert(/progress/i.test(elements['document-handoff-status'].textContent), 'busy preview not communicated');
  input.files = [file('new.txt')]; changeHandler();
  returnToChatFromDocumentIntake();
  finishPreview(await previewResponse(file('chosen.txt')));
  await previewing;
  assert(chatActive() && names().length === 0 && elements['document-import-button'].disabled, 'late superseded preview revived selection or navigated');
  openDocumentIntakeFromChat();
  previewHandler = previewResponse;
  await previewSelectedDocuments();
  assert(names().join() === 'new.txt', 'new chooser selection not reviewed');
  await savePreviewedDocuments();
  returnToChatFromDocumentIntake();
  chatPreserved();
  // Picker cancel does not generate a change event. A direct empty preview
  // must also leave a dropped review and its exact generation untouched.
  await drop('chat-document-drop-zone', [file('retained.txt')]).pending;
  const retainedGeneration = _documentPreviewGeneration;
  await previewSelectedDocuments();
  assert(names().join() === 'retained.txt' && _documentPreviewGeneration === retainedGeneration,
    'empty chooser preview discarded dropped review');
  await savePreviewedDocuments();

  // Stop a partial preview batch, save only the reviewed file, then explicitly
  // re-drop the unprocessed remainder. No hidden continuation or duplicate.
  let finishPartial;
  previewHandler = f => new Promise(r => { finishPartial = r; });
  returnToChatFromDocumentIntake();
  const partial = drop('chat-document-drop-zone', [file('partial-A.txt'), file('partial-B.txt')]);
  _cancelDocumentQueue = true;
  finishPartial(await previewResponse(file('partial-A.txt')));
  await partial.pending;
  assert(names().join() === 'partial-A.txt' && !previewCalls.includes('partial-B.txt'), 'cancelled preview dispatched remainder');
  await savePreviewedDocuments();
  previewHandler = previewResponse;
  await drop('document-drop-zone', [file('partial-B.txt')]).pending;
  assert(names().join() === 'partial-B.txt', 'explicit re-drop of cancelled remainder failed');
  await savePreviewedDocuments();

  // Exercise the actual optional approval controls. Navigation alone does not
  // change an approval; selecting another conversation does invalidate it.
  function reviewElement() {
    const events = {};
    return {value:'', textContent:'', checked:false, appendChild(){}, remove(){},
      addEventListener(name, fn){events[name]=fn;}, fire(name){return events[name]();}};
  }
  elements['document-association-reviews'] = reviewElement();
  document.createElement = reviewElement;
  previewHandler = f => Promise.resolve({ok:true,json:async()=>({success:true,
    preview:{...previewFor(f), association_available:true, file_type:'.txt'}})});
  returnToChatFromDocumentIntake();
  await drop('chat-document-drop-zone', [file('approved.txt')]).pending;
  const approved = _documentPreviewQueue[0];
  approved.review.concept.value = 'fixture_concept';
  approved.review.aliases.value = 'fixture alias';
  approved.review.approve.checked = true;
  approved.review.approve.fire('change');
  assert(approved.approval, 'association approval failed');
  returnToChatFromDocumentIntake();
  openDocumentIntakeFromChat();
  assert(approved.approval && approved.review.approve.checked, 'tab navigation revoked current approval');
  elements['conversation-select'].value = 'B';
  listeners['conversation-select:change']();
  assert(!approved.approval && !approved.review.approve.checked, 'new conversation inherited prior approval');
  const priorSaves = calls.length;
  await savePreviewedDocuments();
  assert(calls.length === priorSaves && names().join() === 'approved.txt', 'stale approval dispatched or queue lost');
  approved.review.clear.fire('click');
  await savePreviewedDocuments();
  assert(calls.length === priorSaves+1 && !names().length, 'explicit untagged save after approval invalidation failed');
  elements['conversation-select'].value = 'A';
  chatPreserved();

  // A local suggestion is a separate, optional preview, never durable consent.
  const newReview = async (overrides = {}) => {
    previewHandler = f => Promise.resolve({ok:true,json:async()=>({success:true,
      preview:{...previewFor(f),preview_text:'Use satin on east wall',association_available:true,file_type:'.txt',...overrides}})});
    await previewSelectedDocuments([file('scope.txt')]);
    return _documentPreviewQueue[0];
  };
  const suggested = (f, overrides = {}) => ({ok:true, status:200, json:async()=>({
    success:true, source_id:previewFor(f).source_id, preview_sha256:previewFor(f).sha256,
    model:'fixture-local:1', prompt_version:'document-concept-v1',
    suggestion:{concept:'wall_finish',aliases:['coating','wall color'],evidence:'satin on east wall'}, ...overrides
  })});
  const associationKey = 'approved_document_association_v1';
  const auth = {'X-Preview-Test':'synthetic'};
  global.restrictedUploadHeaders = () => auth;
  for (const override of [{file_type:'.pdf'},{chunk_count:2},{association_available:false},{association_available:'true'},{already_imported:true}]) {
    assert(!(await newReview(override)).review?.suggest, 'ineligible file offered AI association');
  }
  let item = await newReview();
  let r = item.review;
  assert(r.suggest && r.suggest.textContent === 'Suggest with local AI' && !suggestCalls.length, 'explicit local suggestion missing');
  suggestHandler = f => Promise.resolve(suggested(f));
  await r.suggest.fire('click');
  const request = suggestCalls[0];
  assert(request.method==='POST' && request.headers===auth && request.body.file===item.file &&
    JSON.stringify(request.body.preview_sha256)===JSON.stringify([item.preview.sha256]) &&
    JSON.stringify(request.body.authorize_local_suggestion)==='["true"]' && !request.body[associationKey],
    'suggestion request not bound to exact file, consent and preview');
  assert(!r.useSuggestion.hidden && r.proposal.textContent.includes('wall color') &&
    r.proposal.textContent.includes('satin on east wall') &&
    !r.concept.value && !r.aliases.value && !item.approval && !r.approve.checked, 'suggestion was applied or approved automatically');
  assert(r.proposal.textContent.includes('Reported model: fixture-local:1') &&
    r.proposal.textContent.includes('Prompt version: document-concept-v1'), 'current advisory provenance omitted');
  await savePreviewedDocuments();
  assert(!savedFields[associationKey] && !savedFields.authorize_local_suggestion && !names().length, 'ignored proposal affected ordinary import');
  item = await newReview();
  r = item.review;
  await r.suggest.fire('click');
  r.useSuggestion.fire('click');
  assert(r.concept.value==='wall_finish' && r.aliases.value==='coating, wall color' &&
    !r.approve.checked && !item.approval && r.useSuggestion.hidden && !r.proposal.textContent, 'use should only populate editable fields and clear provenance');
  const beforeReview = calls.length;
  await savePreviewedDocuments();
  assert(calls.length===beforeReview && names().length===1, 'unapproved suggestion dispatched');
  r.aliases.value = 'owner phrase'; r.aliases.fire('input');
  r.approve.checked = true; r.approve.fire('change');
  await savePreviewedDocuments();
  const payload = JSON.parse(savedFields[associationKey][0]);
  assert(payload.preview_sha256===item.preview.sha256 && payload.links.length===1 &&
    !('evidence' in payload.links[0]) && payload.links[0].aliases.join()==='owner phrase' && payload.links[0].state==='selected_existing' &&
    !savedFields.authorize_local_suggestion && !('model' in payload.links[0]) &&
    !('prompt_version' in payload.links[0]) && !r.proposal.textContent, 'save did not use only the reviewed edit');

  r = (await newReview()).review;
  await r.suggest.fire('click');
  r.aliases.value = 'manual entry'; r.aliases.fire('input');
  r.useSuggestion.fire('click');
  const beforeEdit = suggestCalls.length;
  await r.suggest.fire('click');
  assert(!r.concept.value && r.aliases.value==='manual entry' && r.useSuggestion.hidden &&
    suggestCalls.length===beforeEdit, 'suggestion overwrote or ignored existing edits');

  // Metadata is advisory and independent of suggestion validity. Never display
  // untrusted strings partially or carry reported provenance to editable fields.
  const safeModel = 'm' + 'x'.repeat(127), safeVersion = 'v' + '1'.repeat(63);
  suggestHandler = f => suggested(f, {model:safeModel,prompt_version:safeVersion});
  r = (await newReview()).review; await r.suggest.fire('click');
  assert(r.proposal.textContent.includes('Reported model: '+safeModel) &&
    r.proposal.textContent.includes('Prompt version: '+safeVersion), 'bounded identifier rejected');
  r.clear.fire('click'); assert(!r.proposal.textContent && r.useSuggestion.hidden, 'clear retained provenance');
  for (const metadata of [
    {model:undefined}, {prompt_version:undefined}, {model:null}, {prompt_version:null},
    {model:42}, {prompt_version:[]}, {model:''}, {prompt_version:''},
    {model:'m'.repeat(129)}, {prompt_version:'v'.repeat(65)},
    {model:'<img src=x onerror=alert(1)>'}, {prompt_version:'<script>bad</script>'},
    {model:'model\n'}, {prompt_version:'version\n'}, {model:'model\u202e'},
    {prompt_version:'v 1'}, {model:' leading'}, {prompt_version:'trailing '},
    {model:'m\u0000'}, {prompt_version:{private:'detail'}}
  ]) {
    suggestHandler = f => suggested(f, metadata);
    item = await newReview(); r = item.review; await r.suggest.fire('click');
    assert(r.proposal.textContent.includes('Suggestion provenance unavailable.') &&
      r.proposal.textContent.includes('wall color') && !r.useSuggestion.hidden &&
      !r.proposal.textContent.includes('Reported model:') && !r.proposal.textContent.includes('Prompt version:') &&
      !r.proposal.textContent.includes('<') && !item.approval, 'malformed metadata exposed or valid advice lost');
    r.useSuggestion.fire('click');
    assert(!r.proposal.textContent && !item.approval && !r.approve.checked, 'invalid provenance attached to draft');
    r.clear.fire('click');
    await savePreviewedDocuments();
    assert(!names().length && !savedFields[associationKey], 'metadata failure blocked ordinary import');
  }
  // An old result must not replace the provenance from a newer request for the
  // same preview, even after a clear starts a new request.
  item = await newReview(); r = item.review;
  let finishOld;
  suggestHandler = () => new Promise(resolve => { finishOld = resolve; });
  const old = r.suggest.fire('click');
  r.clear.fire('click');
  suggestHandler = f => suggested(f, {model:'new-local:2',prompt_version:'document-concept-v2'});
  await r.suggest.fire('click');
  const currentProvenance = r.proposal.textContent;
  assert(currentProvenance.includes('Reported model: new-local:2'), 'new request missing provenance');
  finishOld(suggested(item.file, {model:'old-local:1',prompt_version:'old-prompt'}));
  await old;
  assert(r.proposal.textContent===currentProvenance && !r.useSuggestion.hidden, 'old response replaced newer provenance');
  // A presented proposal disappears on conversation change.
  elements['conversation-select'].value = 'B'; listeners['conversation-select:change']();
  assert(!r.proposal.textContent && r.useSuggestion.hidden, 'conversation change retained provenance');
  elements['conversation-select'].value = 'A'; listeners['conversation-select:change']();

  for (const handler of [
    f => suggested(f, {source_id:'wrong'}), f => suggested(f, {preview_sha256:'0'.repeat(64)}),
    f => suggested(f, {suggestion:{concept:'bad',aliases:['one,two'],evidence:'satin'}}),
    f => suggested(f, {suggestion:{concept:'bad',aliases:['one','two','three','four'],evidence:'satin'}}),
    f => suggested(f, {suggestion:{concept:'bad',aliases:['one'],evidence:'absent quote'}}),
    () => ({ok:false,status:503,json:async()=>({error:'private detail'})}),
    () => Promise.reject(Error('private detail'))
  ]) {
    suggestHandler = handler;
    r = (await newReview()).review;
    await r.suggest.fire('click');
    assert(r.useSuggestion.hidden && !r.suggest.disabled && !r.concept.value && !r.aliases.value &&
      r.proposal.textContent && !r.proposal.textContent.includes('private detail') &&
      !r.proposal.textContent.includes('Reported model:') && !r.proposal.textContent.includes('Prompt version:'), 'invalid or failed suggestion not contained');
    await savePreviewedDocuments();
    assert(!names().length && !savedFields[associationKey], 'suggestion failure blocked ordinary save');
  }
  for (const action of ['edit','clear','switch','replace','save','failedSave']) {
    item = await newReview();
    r = item.review;
    let finish;
    suggestHandler = () => new Promise(resolve => { finish = resolve; });
    const count = suggestCalls.length;
    const pending = r.suggest.fire('click');
    r.suggest.fire('click');
    assert(suggestCalls.length===count+1, 'duplicate AI request');
    if (action==='edit') { r.concept.value='mine'; r.concept.fire('input'); }
    if (action==='clear') r.clear.fire('click');
    if (action==='switch') for (const id of ['B','A']) {
      elements['conversation-select'].value = id; listeners['conversation-select:change']();
    }
    if (action==='replace') await newReview();
    if (action==='save' || action==='failedSave') {
      saveHandler = f => response(f,{ok:action==='save'});
      await savePreviewedDocuments();
      saveHandler = f => response(f);
    }
    const priorText = r.proposal.textContent;
    finish(suggested(item.file));
    await pending;
    r.useSuggestion.fire('click');
    assert(r.useSuggestion.hidden && r.proposal.textContent===priorText &&
      r.concept.value===(action==='edit'?'mine':'') && !r.aliases.value && !item.approval, 'late suggestion applied after '+action);
  }
  delete document.createElement;

  calls = []; previewCalls = [];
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
