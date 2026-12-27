const fs=require('fs'),assert=require('assert');
global.window=global;
const elements={};
global.document={getElementById(id){return elements[id]||(elements[id]={value:'',checked:false,textContent:'',style:{},disabled:false});}};
global.RESTRICTED_IDENTITY='dashboard-operator';global.RESTRICTED_TOKEN='offline';
global.addLog=()=>{};
let calls=[],handler;
global.fetch=(url,options)=>{
  const body=options.body?JSON.parse(options.body):null;
  calls.push({url,body,headers:options.headers});
  const result=handler(url,body);
  return Promise.resolve({status:result.status,text:async()=>JSON.stringify(result.data)});
};
const source=fs.readFileSync('project_guardian/ui_control_panel.py','utf8');
eval(source.slice(source.indexOf('        function restrictedHeaders()'),source.indexOf('        // Introspection Functions')));
const el=id=>document.getElementById('restricted-fact-'+id);
const approve=(mode,concept='packaging_choice',alias='shipping wrap',project='')=>{
  if(typeof window.reviewRestrictedFactAssociation!=='function') return false;
  el(mode+'-concept').value=concept;el(mode+'-aliases').value=alias;el(mode+'-project').value=project;
  el(mode+'-approve').checked=true;
  window.reviewRestrictedFactAssociation(mode);
  return true;
};
const existing={fact_id:'fact_1234567890abcdef',revision:1,statement:'Warehouse clerk selected amber packaging.'};
const settle=()=>new Promise(resolve=>setImmediate(resolve));
const response=(url,body)=>({status:200,data:url.endsWith('/history')?{ok:true,revisions:[]}:{ok:true,fact:{...existing,statement:body.statement,revision:url.endsWith('/corrections')?2:1}}});
(async()=>{
  handler=response;
  if(process.argv.includes('--recover')){
    const config=JSON.parse(fs.readFileSync(0,'utf8'));
    selectRestrictedFact(config.fact.fact_id,config.fact.revision,config.fact.statement);
    el('correction').value=config.statement;approve('correct');
    el('matches').textContent='old match';el('history').textContent='old history';
    handler=(url)=>url.endsWith('/retrieve')?config.retrieve:config.conflict;
    await correctRestrictedFact();
    assert.equal(window._restrictedFactId,'');assert(!el('correct-approve').checked);
    assert.equal(el('matches').textContent,'');assert.equal(el('history').textContent,'');
    el('query').value='Warehouse clerk selected packaging';
    await retrieveRestrictedFacts();
    assert.equal(window._restrictedFactId,'');assert(!el('correct-approve').checked);
    assert.equal(el('correction').value,config.statement);
    assert.equal(el('correct-aliases').value,'shipping wrap');
    assert.equal(el('matches').textContent,'');
    await correctRestrictedFact();assert.equal(calls.length,1);
    discardRestrictedCorrectionDraft();
    assert.equal(el('correction').value,'');assert.equal(el('correct-aliases').value,'');
    await retrieveRestrictedFacts();
    assert.equal(calls.length,2);assert.equal(window._restrictedFactId,'');
    assert.match(el('status').textContent,/memory not ready/);
    console.log('PASS stale writer UI clears selection and approval; draft retained until explicit discard, no retry');
    return;
  }
  if(process.argv.includes('--emit')){
    const config=JSON.parse(fs.readFileSync(0,'utf8'));
    if(config.mode==='correct') selectRestrictedFact(config.fact.fact_id,config.fact.revision,config.fact.statement);
    el(config.mode==='save'?'statement':'correction').value=config.statement;
    if(config.approve) approve(config.mode,config.concept,config.alias,config.project||'');
    if(config.mode==='save') await saveRestrictedFact(); else await correctRestrictedFact();
    await settle();
    console.log(JSON.stringify(calls.filter(c=>c.body&&c.body.statement)));
    return;
  }
  el('statement').value=existing.statement;
  const has=approve('save');
  await saveRestrictedFact();await settle();
  assert(has,'normal fact Save has no association review');
  assert.deepEqual(calls[0].body.approved_semantic_links_v1,[{concept:'packaging_choice',aliases:['shipping wrap'],state:'selected_existing'}]);
  calls=[];selectRestrictedFact(existing.fact_id,1,existing.statement);
  el('correction').value='Warehouse clerk selected silver packaging.';
  approve('correct');await correctRestrictedFact();await settle();
  assert.equal(calls[0].body.expected_revision,1);
  assert.equal(calls[0].body.expected_statement,existing.statement);
  assert.equal(calls[0].body.approved_semantic_links_v1[0].aliases[0],'shipping wrap');
  calls=[];el('statement').value='A newly reviewed statement.';
  approve('save');el('statement').value='A replacement after approval.';
  await saveRestrictedFact();assert.equal(calls.length,0);
  clearRestrictedFactApproval('save');await saveRestrictedFact();assert(!calls[0].body.approved_semantic_links_v1);
  calls=[];selectRestrictedFact(existing.fact_id,1,existing.statement);
  el('correction').value='An explicitly revised statement.';approve('correct');
  selectRestrictedFact('fact_5555555555555555',1,'Another fact in the store.');
  selectRestrictedFact(existing.fact_id,1,existing.statement);
  await correctRestrictedFact();assert.equal(calls.length,0);
  approve('correct','packaging_choice','shipping wrap','shipping_project');
  el('correct-aliases').value='different phrase';
  await correctRestrictedFact();assert.equal(calls.length,0);
  approve('correct','packaging_choice','shipping wrap','shipping_project');
  handler=()=>({status:409,data:{ok:false,error:'revision_conflict'}});
  await correctRestrictedFact();assert.equal(calls[0].body.approved_semantic_links_v1[0].project_id,'shipping_project');
  assert.equal(window._restrictedFactId,'');assert(!el('correct-approve').checked);
  assert.equal(calls.length,1);await correctRestrictedFact();assert.equal(calls.length,1);
  // Ordinary correction still works, with a reviewed target but no association.
  handler=response;clearRestrictedFactApproval('correct');selectRestrictedFact(existing.fact_id,2,'Another current statement.');
  el('correction').value='Ordinary untagged new statement.';
  calls=[];await correctRestrictedFact();assert.equal(calls[0].body.expected_revision,2);
  assert(!calls[0].body.approved_semantic_links_v1);
  // A separate explicit Save may finish while a correction draft is typed.
  // Its success must not retarget that draft to the newly saved fact.
  const priorId=window._restrictedFactId,priorRevision=window._restrictedFactRevision;
  handler=(_url,body)=>({status:201,data:{ok:true,fact:{
    fact_id:'fact_abcdef0123456789',revision:1,statement:body.statement}}});
  el('statement').value='A distinct synthetic fact to save.';
  const lateSave=saveRestrictedFact();
  el('correction').value='A correction typed during the save.';
  approve('correct');
  const retained=JSON.stringify(window._restrictedFactApprovals.correct);
  assert(retained);await lateSave;
  assert.equal(window._restrictedFactId,priorId);assert.equal(window._restrictedFactRevision,priorRevision);
  assert.equal(el('correction').value,'A correction typed during the save.');
  assert.equal(JSON.stringify(window._restrictedFactApprovals.correct),retained);
  discardRestrictedCorrectionDraft();
  assert.equal(el('correction').value,'');assert(!el('correct-approve').checked);
  console.log('PASS explicit fact association Save/Correct, edit, stale selection/revision, project, ordinary path, late save');
})().catch(err=>{console.error(err);process.exit(1);});
