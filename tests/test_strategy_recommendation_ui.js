/* Actual embedded task selection and recommendation caller. --bridge is used by Python callbacks. */
const fs=require('fs'), assert=require('assert');
const source=fs.readFileSync('project_guardian/ui_control_panel.py','utf8');
function embedded(a,b){
    const start=source.indexOf(a), end=source.indexOf(b,start);
    assert(start>=0 && end>start);
    return source.slice(start,end).replace(/\\\\/g,'\\');
}
const elements=new Map(), requests=[];
const document={getElementById(id){
    if(!elements.has(id)) elements.set(id,{style:{},value:'',checked:false,textContent:'',innerHTML:''});
    return elements.get(id);
}};
const el=id=>document.getElementById(id);
const step='step_aaaaaaaaaaaa', other='step_bbbbbbbbbbbb', cid='conv_aaaaaaaaaaaaaaaa';
const fixture={success:true,conversation:{conversation_id:cid,checkpoint_revision:3,objective:'Calculate amount',constraints:['Do not purchase','Exclude freight'],
    outstanding_steps:[],task_steps:[{step_id:step,status:'completed',capability:'calculator.labor'},
        {step_id:other,status:'pending',capability:'local.documents.search'}]}};
const bridge=process.argv.includes('--bridge');
const planBridge=process.argv.includes('--plan-bridge');
const payload=(bridge||planBridge)?JSON.parse(fs.readFileSync(0,'utf8')):{detail:fixture,step};
const detail=payload.detail, id=detail.conversation.conversation_id;
const window={_activeConversationId:id,_escapeHtml:s=>String(s),refreshConversations:()=>{}};
const CONTAINED_DASHBOARD=true, RESTRICTED_IDENTITY='dashboard-operator', RESTRICTED_TOKEN='synthetic-credential';
const fetch=(url,opts)=>new Promise((resolve,reject)=>{
    assert.equal(opts.headers['X-Elysia-Identity'], RESTRICTED_IDENTITY);
    assert.equal(opts.headers['X-Elysia-Token'], RESTRICTED_TOKEN);
    requests.push({url,opts,resolve,reject});
});
eval(embedded('        function restrictedHeaders()', '        function setRestrictedStatus('));
eval(embedded('        window._taskStateSnapshot = null;','        window.bindLaborStep = function('));
eval(embedded('        window.saveTaskState = function(', '        window._planValidated = null;'));
eval(embedded('        window._planValidated = null;','        window.evaluateSelectedPlanStep ='));
const reply=(req,data,status=200)=>req.resolve({ok:status<400,status,json:async()=>data});
const tick=()=>new Promise(resolve=>setImmediate(resolve));
async function load(data=detail){
    const p=window.loadTaskStatePanel(id);
    reply(requests.shift(),data);await p;
}
function show(){
    window.rankCapabilitiesForGoal();
    const req=requests.shift();assert(req);return req;
}
(async()=>{
    await load();
    if(planBridge){
        window.setDocumentReviewConversation=cid=>{window._activeConversationId=cid;};
        window.proposeCapabilityPlan();
        const proposal=requests.shift();assert.equal(proposal.url,'/api/composition/propose');
        reply(proposal,payload.proposal);await tick();
        window.applyValidatedPlanToTaskState();
        const apply=requests.shift();assert(apply);
        console.log(JSON.stringify({proposal:JSON.parse(proposal.opts.body),url:apply.url,body:JSON.parse(apply.opts.body)}));
        return;
    }
    if(payload.step)window.selectPlanStep(payload.step);
    let req=show();
    if(bridge){
        if(payload.response){
            reply(req,payload.response);await tick();
            console.log(JSON.stringify({view:el('plan-ranking-view').textContent,status:el('plan-progress-status').textContent}));
        }else console.log(JSON.stringify({url:req.url,body:JSON.parse(req.opts.body)}));
        return;
    }
    const body=JSON.parse(req.opts.body);
    assert.equal(req.url,'/api/composition/rank-capabilities');
    assert.equal(body.conversation_id,id);
    assert.equal(body.step_id,step);
    assert.equal(body.expected_revision,3);
    // A new selection must invalidate both in-flight results and old displayed ranking.
    window.selectPlanStep(other);
    const newReq=show();
    const response={success:true,recommended_capability:'calculator.labor',
        recommendation_basis:'measured_history',selection_rationale:'old history',authorization_granted:false};
    reply(req,response);await tick();
    assert(!el('plan-ranking-view').textContent.includes('old history'));
    reply(newReq,{success:true,recommended_capability:'local.documents.search',
        recommendation_basis:'current_suitability',selection_rationale:'new selection',authorization_granted:false});
    await tick();assert.match(el('plan-ranking-view').textContent,/new selection/);
    req=show();await load();
    reply(req,response);await tick();
    assert(!el('plan-ranking-view').textContent.includes('old history'));
    window.selectPlanStep(step);req=show();
    window._activeConversationId='other';++window._taskStateLoadGeneration;
    el('plan-ranking-view').textContent='new conversation';
    req.reject(new Error('old failure'));await tick();
    assert.equal(el('plan-ranking-view').textContent,'new conversation');
    window._activeConversationId=id;await load();
    window.proposeCapabilityPlan();
    req=requests.shift();assert.equal(req.url,'/api/composition/propose');
    assert.deepStrictEqual(JSON.parse(req.opts.body),{
        goal:'Calculate amount',conversation_id:id,constraints:['Do not purchase','Exclude freight']
    });
    const plan={objective:'Calculate amount',constraints:['Do not purchase','Exclude freight'],
        steps:[{capability:'calculator.labor',expected_outcome:'Calculate amount'}]};
    reply(req,{success:true,validated:plan});await tick();
    window.setDocumentReviewConversation=()=>{};
    const formBefore=el('task-state-outstanding').value;
    window.applyValidatedPlanToTaskState();
    req=requests.shift();assert(req);
    assert.deepStrictEqual(JSON.parse(req.opts.body).plan_context,{
        objective:plan.objective,constraints:plan.constraints
    });
    assert.equal(JSON.parse(req.opts.body).expected_revision,3);
    reply(req,{success:false,error:'Plan objective or constraints changed'},409);await tick();
    assert.equal(el('task-state-outstanding').value,formBefore);
    assert.match(el('task-state-save-status').textContent,/changed/);
    // Explicit manual edits are still ordinary revision-scoped requests.
    el('task-state-next-action').value='Manual next action';window.saveTaskState();
    req=requests.shift();assert(!('plan_context' in JSON.parse(req.opts.body)));
    reply(req,{success:false,error:'fixture'},409);await tick();
    let saves=0;window.saveTaskState=()=>{saves++;};
    window.applyValidatedPlanToTaskState();assert.equal(saves,1);
    window._taskStateSnapshot.constraints.push('Exclude taxes');
    window.applyValidatedPlanToTaskState();assert.equal(saves,1);
    assert.match(el('plan-progress-status').textContent,/changed/);
    window._activeConversationId='';el('plan-goal-input').value='New goal; exclude freight';
    window.proposeCapabilityPlan();req=requests.shift();
    const newPlan={...plan,objective:'New goal; exclude freight',constraints:[]};
    reply(req,{success:true,validated:newPlan});await tick();
    el('plan-goal-input').value='New goal';
    window.applyValidatedPlanToTaskState();assert.equal(requests.length,0);
    el('plan-goal-input').value=newPlan.objective;
    window.applyValidatedPlanToTaskState();req=requests.shift();
    assert.equal(req.url,'/api/conversations');
    assert.equal(JSON.parse(req.opts.body).objective,newPlan.objective);
    assert.deepStrictEqual(JSON.parse(req.opts.body).constraints,[]);
    console.log('PASS actual ranking request, selection/revision/conversation and delayed-response fences');
})().catch(e=>{console.error(e);process.exitCode=1;});
