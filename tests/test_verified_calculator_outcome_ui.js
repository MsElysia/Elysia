const fs = require('fs'), assert = require('assert');
const source = fs.readFileSync('project_guardian/ui_control_panel.py','utf8');
const start=source.indexOf('        window.executeBoundStep =');
const end=source.indexOf('        window.reopenTaskStep =',start);
const elements={
    'task-state-save-status':{textContent:''},
    'task-state-expected-revision':{value:'2'},
    'authorize-step-calculator':{checked:true},
    'authorize-step-record':{checked:true}
};
const status=elements['task-state-save-status'];
global.document={getElementById:id=>elements[id]||null};
function deferred(){
    let resolve,reject;
    const promise=new Promise((yes,no)=>{resolve=yes;reject=no;});
    return {promise,resolve,reject};
}
let requests=[],refreshes=[],conversationRefreshes=0;
global.window={
    _activeConversationId:'conv_fixture',
    _taskStateLoadGeneration:0,
    _currentTaskConversation:()=>window._activeConversationId,
    _taskStateSnapshot:{revision:3},
    loadTaskStatePanel:id=>{
        // Match the real panel's conversation check and generation change.
        if (id!==window._currentTaskConversation()) return;
        window._taskStateLoadGeneration++;
        status.textContent='Refreshing task state...';
        const pending=deferred();
        refreshes.push(pending);
        return pending.promise;
    },
    refreshConversations:()=>{conversationRefreshes++;}
};
const CONTAINED_DASHBOARD=true, RESTRICTED_IDENTITY='dashboard-operator', RESTRICTED_TOKEN='synthetic-credential';
global.fetch=(url,opts)=>{
    assert.equal(opts.headers['X-Elysia-Identity'], RESTRICTED_IDENTITY);
    assert.equal(opts.headers['X-Elysia-Token'], RESTRICTED_TOKEN);
    const pending=deferred();
    requests.push({...pending,url,opts});
    return pending.promise;
};
eval(source.slice(source.indexOf('        function restrictedHeaders()'),source.indexOf('        function setRestrictedStatus(')) + source.slice(start,end));
const tick=()=>new Promise(resolve=>setImmediate(resolve));
const pendingBody={success:true,verified:true,receipt:{result:'1680'},
    checkpoint:{revision:3},outcome_feedback_status:'pending'};
function reply(request,body=pendingBody,http=200){
    request.resolve({status:http,json:async()=>body});
}
function execute(){
    // Each intentional dispatch needs fresh one-time grants.
    elements['authorize-step-calculator'].checked=true;
    elements['authorize-step-record'].checked=true;
    window.executeBoundStep('step_fixture');
    assert(!elements['authorize-step-calculator'].checked && !elements['authorize-step-record'].checked);
    return requests.at(-1);
}
function switchTo(id,message){
    window._activeConversationId=id;
    ++window._taskStateLoadGeneration;
    status.textContent=message;
}
function assertNoRefresh(before){
    assert.equal(refreshes.length,before[0],'stale response refreshed current panel');
    assert.equal(conversationRefreshes,before[1],'stale response refreshed conversation list');
}
function refreshCount(){return [refreshes.length,conversationRefreshes];}

(async()=>{
    // A pending execution response arrives only after switching A -> B.
    let request=execute(), before=refreshCount();
    switchTo('conv_other','Conversation B ready');
    reply(request);
    await tick();
    assert.equal(status.textContent,'Conversation B ready','old success mislabeled new conversation');
    assertNoRefresh(before);

    // HTTP rejection and network/JSON errors cannot overwrite a newer view either.
    for(const mode of ['http','network','json']){
        switchTo('conv_fixture','Conversation A ready');
        request=execute();before=refreshCount();
        switchTo('conv_other','Conversation B ready');
        if(mode==='http') reply(request,{success:false,error:'old rejection'},400);
        if(mode==='network') request.reject(new Error('old network error'));
        if(mode==='json') request.resolve({status:200,json:async()=>{throw new Error('old JSON error');}});
        await tick();
        assert.equal(status.textContent,'Conversation B ready',mode+' error overwrote newer view');
        assertNoRefresh(before);
    }

    // Identity alone is insufficient when the same conversation is revisited.
    switchTo('conv_fixture','Conversation A ready');
    request=execute();before=refreshCount();
    switchTo('conv_other','Conversation B ready');
    switchTo('conv_fixture','Conversation A revisited');
    reply(request);await tick();
    assert.equal(status.textContent,'Conversation A revisited');
    assertNoRefresh(before);

    // Resolving JSON itself may be asynchronous after fetch already returned.
    request=execute();before=refreshCount();
    const body=deferred();
    request.resolve({status:200,json:()=>body.promise});
    await tick();
    switchTo('conv_other','Conversation B ready');
    body.resolve(pendingBody);await tick();
    assert.equal(status.textContent,'Conversation B ready');
    assertNoRefresh(before);

    // A newer execution in the same view supersedes the older response.
    switchTo('conv_fixture','Conversation A ready');
    const older=execute(), newer=execute();before=refreshCount();
    reply(older);await tick();
    assert.equal(status.textContent,'Executing authorized bound step...');
    assertNoRefresh(before);
    reply(newer);await tick();
    assert.equal(refreshes.length,before[0]+1);
    assert.equal(conversationRefreshes,before[1]+1);
    status.textContent='';
    refreshes.at(-1).resolve();await tick();
    assert.match(status.textContent,/verified.*feedback pending/);

    // Persisted projection overrides the older execute response (conflict or later credit).
    for (const projected of ['unavailable','recorded']) {
        request=execute();reply(request);await tick();
        window._taskStateSnapshot.calculatorFeedback={step_fixture:{status:projected}};
        status.textContent='';
        refreshes.at(-1).resolve();await tick();
        assert.equal(status.textContent,'','old pending response contradicted persisted projection');
    }
    delete window._taskStateSnapshot.calculatorFeedback;

    // Existing post-refresh guard still prevents switching after execute resolves.
    request=execute();reply(request);await tick();
    switchTo('conv_other','Conversation B ready');
    refreshes.at(-1).resolve();await tick();
    assert.equal(status.textContent,'Conversation B ready');

    // Current-view errors remain useful; current recorded result still refreshes.
    switchTo('conv_fixture','Conversation A ready');
    request=execute();reply(request,{success:false,error:'current rejection'},400);await tick();
    assert.equal(status.textContent,'Execute rejected: current rejection');
    request=execute();request.reject(new Error('current network error'));await tick();
    assert.match(status.textContent,/Execute failed:.*current network error/);
    request=execute();before=refreshCount();
    reply(request,{...pendingBody,outcome_feedback_status:'recorded'});await tick();
    assert.equal(refreshes.length,before[0]+1);
    status.textContent='';
    refreshes.at(-1).resolve();await tick();
    assert.equal(status.textContent,'');
    console.log('PASS deferred execute responses, errors, revisits, superseding requests and current feedback status');
})().catch(e=>{console.error(e);process.exitCode=1;});
