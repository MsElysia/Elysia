/* Actual embedded dashboard script; --bridge accepts a real GET response and emits its POST. */
const fs = require('fs'), assert = require('assert');
const source = fs.readFileSync('project_guardian/ui_control_panel.py','utf8');
function embedded(a,b) {
    const start=source.indexOf(a), end=source.indexOf(b,start);
    assert(start>=0 && end>start);
    return source.slice(start,end).replace(/\\\\/g,'\\');
}
const elements = new Map(), requests=[];
const document={getElementById(id){
    if(!elements.has(id)) elements.set(id,{style:{},value:'',checked:false,textContent:'',innerHTML:''});
    return elements.get(id);
}};
const el=id=>document.getElementById(id);
const bridge=process.argv.includes('--bridge');
const step='step_aaaaaaaaaaaa', cid='conv_fixture', eid='exec_bbbbbbbbbbbbbbbb';
const fixture={success:true,conversation:{conversation_id:cid,checkpoint_revision:3,
    outstanding_steps:[],task_steps:[{step_id:step,status:'completed',capability:'calculator.labor'}]},
    calculator_learning_feedback:{[step]:{status:'pending',expected_revision:2,execution_id:eid}}};
const detail=bridge?JSON.parse(fs.readFileSync(0,'utf8')):fixture;
const id=detail.conversation.conversation_id;
const window={_activeConversationId:id,_escapeHtml:s=>String(s),refreshConversations:()=>{}};
const CONTAINED_DASHBOARD=true, RESTRICTED_IDENTITY='dashboard-operator', RESTRICTED_TOKEN='synthetic-credential';
const fetch=(url,opts)=>new Promise((resolve,reject)=>{
    assert.equal(opts.headers['X-Elysia-Identity'], RESTRICTED_IDENTITY);
    assert.equal(opts.headers['X-Elysia-Token'], RESTRICTED_TOKEN);
    requests.push({url,opts,resolve,reject});
});
eval(embedded('        function restrictedHeaders()', '        function setRestrictedStatus('));
eval(embedded('        window._taskStateSnapshot = null;','        window.bindLaborStep = function('));
if(source.includes('        window.recoverCalculatorFeedback ='))
    eval(embedded('        window.recoverCalculatorFeedback =','        window.executeBoundStep ='));
const reply=(req,data,status=200)=>req.resolve({ok:status<400,status,json:async()=>data});
const tick=()=>new Promise(resolve=>setImmediate(resolve));
async function load(data=detail) {
    const pending=window.loadTaskStatePanel(id);
    reply(requests.shift(),data);
    await pending;
}
function action(){
    const html=el('task-steps-list').innerHTML;
    const match=html.match(/onclick="(recoverCalculatorFeedback\('[^']+',\d+\))"/);
    assert(match,'pending dashboard lacks a reachable retry action');
    return ()=>Function('recoverCalculatorFeedback', 'return '+match[1])(window.recoverCalculatorFeedback);
}
function grants(){
    el('authorize-step-calculator').checked=true;
    el('authorize-step-record').checked=true;
}
(async()=>{
    await load();
    const projected=Object.values(detail.calculator_learning_feedback||{})[0];
    if(projected && projected.status==='recorded'){
        assert.match(el('task-steps-list').innerHTML,/Learning feedback recorded/);
        assert(!el('task-steps-list').innerHTML.includes('Retry learning feedback only'));
        if(bridge) console.log(JSON.stringify({recorded:true}));
        return;
    }
    if(projected && projected.status==='unavailable'){
        assert.match(el('task-steps-list').innerHTML,/Learning feedback unavailable/);
        assert(!el('task-steps-list').innerHTML.includes('Learning feedback recorded'));
        assert(!el('task-steps-list').innerHTML.includes('Retry learning feedback only'));
        assert.equal(requests.length,0);
        if(bridge) console.log(JSON.stringify({unavailable:true}));
        return;
    }
    const retry=action();
    assert.match(el('task-steps-list').innerHTML,/Learning feedback pending/);
    assert.match(el('task-steps-list').innerHTML,/Reopen step/);
    retry();assert.equal(requests.length,0);
    assert.match(el('task-state-save-status').textContent,/fresh calculator and completion/);
    grants();retry();
    const req=requests.shift();assert(req);
    assert(!el('authorize-step-calculator').checked && !el('authorize-step-record').checked);
    assert.deepEqual(JSON.parse(req.opts.body),{
        execution_id:projected.execution_id,expected_revision:projected.expected_revision,
        authorize_calculator:true,authorize_record_completion:true,recover_calculator_feedback_only:true});
    retry();assert.equal(requests.length,0,'duplicate stale click dispatched');
    if(bridge) {
        console.log(JSON.stringify({url:req.url,body:JSON.parse(req.opts.body)}));return;
    }
    // Old callbacks cannot modify or refresh the new view.
    window._activeConversationId='other';++window._taskStateLoadGeneration;
    el('task-state-save-status').textContent='new view';
    reply(req,{success:true,verified:true,executed:false});await tick();
    assert.equal(el('task-state-save-status').textContent,'new view');assert.equal(requests.length,0);
    window._activeConversationId=id;await load();grants();retry();
    assert.equal(requests.length,0,'button from previous render dispatched');
    action()();const current=requests.shift();assert(current);
    reply(current,{success:true,verified:true,executed:false,outcome_feedback_status:'recorded'});await tick();
    const get=requests.shift();assert(get && !get.opts.method);
    const recorded={...detail,calculator_learning_feedback:{[step]:{status:'recorded'}}};
    reply(get,recorded);await tick();
    assert.match(el('task-steps-list').innerHTML,/Learning feedback recorded/);
    assert(!el('task-steps-list').innerHTML.includes('Retry learning feedback only'));
    await load({...detail,calculator_learning_feedback:{[step]:{status:'unavailable'}}});
    assert.match(el('task-steps-list').innerHTML,/Learning feedback unavailable/);
    assert(!el('task-steps-list').innerHTML.includes('Retry learning feedback only'));
    console.log('PASS rendered recovery, fresh grants, retained ID, stale click/response, recorded and unavailable');
})().catch(err=>{console.error(err);process.exitCode=1;});
