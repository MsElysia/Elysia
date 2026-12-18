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
global.document={getElementById:id=>elements[id]||null};
let settleRefresh;
global.window={
    _activeConversationId:'conv_fixture',
    _taskStateLoadGeneration:0,
    _currentTaskConversation:()=>window._activeConversationId,
    _taskStateSnapshot:{revision:3},
    loadTaskStatePanel:()=>{
        window._taskStateLoadGeneration++;
        elements['task-state-save-status'].textContent='Refreshing task state...';
        return new Promise(resolve=>{settleRefresh=resolve;});
    },
    refreshConversations:()=>{}
};
global.fetch=()=>Promise.resolve({status:200,json:async()=>({
    success:true,verified:true,receipt:{result:'1680'},checkpoint:{revision:3},
    outcome_feedback_status:'pending'
})});
eval(source.slice(start,end));
const tick=()=>new Promise(resolve=>setImmediate(resolve));
(async()=>{
    window.executeBoundStep('step_fixture');
    await tick();
    elements['task-state-save-status'].textContent='';
    settleRefresh();
    await tick();
    assert.match(elements['task-state-save-status'].textContent,/verified.*feedback pending/);
    window.executeBoundStep('step_fixture');
    await tick();
    window._activeConversationId='conv_other';
    elements['task-state-save-status'].textContent='Other conversation';
    settleRefresh();
    await tick();
    assert.equal(elements['task-state-save-status'].textContent,'Other conversation');
    console.log('PASS calculator feedback pending remains visible after refresh; no late overwrite');
})().catch(e=>{console.error(e);process.exitCode=1;});
