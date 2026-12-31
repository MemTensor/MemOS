import assert from 'node:assert/strict';
import test from 'node:test';
import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { normalizeHook } from '../../src/adapters/_shared/hooks.ts';
import { captureTurn } from '../../src/storage/turn-capture.ts';
import { Deliveries } from '../../src/storage/deliveries.ts';
import { HistoryService } from '../../src/server/history.ts';
import { PluginService, Store } from '../helpers/configured-service.ts';

async function fixture(t: test.TestContext) {
    const home = await mkdtemp(join(tmpdir(),'wb-capture-')), dir = join(home,'.workbuddy/projects/test');
    await mkdir(dir,{recursive:true});
    const path = join(dir,'s.jsonl'), store = new Store(':memory:'), history = new HistoryService(store,{home});
    t.after(async()=>{ history.close(); store.close(); await rm(home,{recursive:true,force:true}); });
    const deliveries=new Deliveries(store);
    const {scopeId}=store.bindProject('P',home,'space','http://fixture','workbuddy');
    const start = Date.parse(String(store.row('SELECT boundAt FROM bindings WHERE objectId=?',scopeId)!.boundAt));
    const user = {type:'message',id:'u',role:'user',content:'question',timestamp:start};
    const answer = {type:'message',id:'a',role:'assistant',content:'answer',status:'completed',timestamp:start+1};
    const end = {type:'acp-terminal-state',requestId:'t',parentId:'a',stopReason:'end_turn',timestamp:start+2};
    const write = (...rows:object[])=>writeFile(path,rows.map(row=>JSON.stringify({
        sessionId:'s',cwd:home,providerData:{conversationRequestId:'t',...('role' in row && row.role==='user'?{startsNewUserRequest:true}:{})},...row
    })+'\n').join(''));
    const hook = async (name:string,extra:object={})=>{
        const event = await normalizeHook('workbuddy',{session_id:'s',cwd:home,transcript_path:path,generation_id:'t',hook_event_name:name,...extra});
        captureTurn(store,event,true);
        store.preparePendingUploads();
    };
    const messages = ()=>store.rows('SELECT message FROM traces ORDER BY id').map(r=>JSON.parse(String(r.message)));
    const batches = ()=>store.rows('SELECT messages FROM batches').map(r=>JSON.parse(String(r.messages)));
    return {store,history,scopeId,deliveries,write,hook,messages,batches,user,answer,end};
}

test('WorkBuddy waits for JSONL across first submit, early Stop, recovery and duplicate notifications',async t=>{
    const f=await fixture(t);
    await f.hook('SessionStart');
    await f.hook('UserPromptSubmit',{prompt:'question'});
    await f.hook('Stop',{last_assistant_message:'answer'});
    assert.deepEqual(f.messages(),[]);
    assert.deepEqual(f.batches(),[]);
    await f.write(f.user,f.answer,f.end);
    await f.history.recoverNative(true);
    f.store.preparePendingUploads();
    assert.equal(f.batches().length,1);
    f.store.db.exec('UPDATE batches SET attempts=1,uploaded=1');
    await f.hook('Stop',{last_assistant_message:'answer'});
    await f.hook('SessionEnd',{text:'answer'});
    assert.deepEqual(f.messages().map(m=>[m.id,m.chat_time]),[['u',new Date(f.user.timestamp).toISOString()],['a',new Date(f.answer.timestamp).toISOString()]]);
    assert.deepEqual(f.batches(),[f.messages()]);
});

test('WorkBuddy does not freeze a completed progress message or a mismatched terminal parent',async t=>{
    const f=await fixture(t);
    const progress={...f.answer,id:'p',content:'working'};
    await f.write(f.user,progress);
    await f.hook('Stop',{last_assistant_message:'answer'});
    await f.history.recoverNative(true);
    f.store.preparePendingUploads();
    assert.deepEqual(f.batches(),[]);
    await f.write(f.user,progress,f.answer,{...f.end,parentId:'p'});
    await f.hook('Stop',{last_assistant_message:'answer'});
    assert.deepEqual(f.batches(),[]);
    await f.write(f.user,progress,f.answer,f.end);
    await f.hook('SessionEnd');
    assert.deepEqual(f.batches().map(b=>b.map((m:any)=>m.id)),[['u','p','a']]);
});

test('WorkBuddy preserves native clock gaps, repairs them and keeps identical answers in distinct turns',async t=>{
    const f=await fixture(t);
    await f.write({...f.user,timestamp:undefined},f.answer,f.end);
    await f.hook('Stop');
    assert.deepEqual(f.batches(),[]);
    await f.write(f.user,f.answer,f.end);
    await f.hook('SessionEnd');
    assert.equal(f.batches().length,1);
    const providerData={conversationRequestId:'next',startsNewUserRequest:true};
    await f.write(f.user,f.answer,f.end,{...f.user,id:'u2',providerData},{...f.answer,id:'a2',providerData},{...f.end,requestId:'next',parentId:'a2'});
    await f.hook('Stop',{generation_id:'next',last_assistant_message:'answer'});
    assert.equal(f.batches().length,2);
    assert.deepEqual(f.messages().map(m=>m.id),['u','a','u2','a2']);
});

test('WorkBuddy never substitutes receipt time or borrows a pre-install prompt',async t=>{
    const f=await fixture(t);
    await f.write({...f.user,timestamp:Date.parse(f.store.memory.captureStart('workbuddy')!)-1},f.answer,f.end);
    await f.hook('UserPromptSubmit',{prompt:'question'});
    await f.hook('Stop',{last_assistant_message:'answer'});
    assert.deepEqual(f.messages().map(m=>m.id),['a']);
    assert.deepEqual(f.batches(),[]);
});

test('WorkBuddy native failure wins over Stop success',async t=>{
    const f=await fixture(t);
    await f.write(f.user,f.answer,{...f.end,stopReason:'error'});
    await f.hook('Stop',{last_assistant_message:'answer'});
    assert.deepEqual(f.batches(),[]);
    assert.equal(f.store.row('SELECT outcome FROM local_turn_state')?.outcome,'failed');
});

test('WorkBuddy coalesces close notifications and recovers the last turn on the service capture tick',async t=>{
    const home=await mkdtemp(join(tmpdir(),'wb-tick-')), path=join(home,'s.jsonl');
    const service=new PluginService(join(home,'plugin'),{home,codexRoots:[]});
    t.after(async()=>{await service.stop();await rm(home,{recursive:true,force:true});});
    const {store}=service;
    const {scopeId}=store.bindProject('P',home,'space',service.config.value.baseUrl,'workbuddy');
    const timestamp=Date.now(), identity={session_id:'s',cwd:home,generation_id:'t',transcript_path:path};
    const user={sessionId:'s',cwd:home,type:'message',providerData:{conversationRequestId:'t',startsNewUserRequest:true},timestamp,id:'q',role:'user',content:'question'};
    const answer={...user,id:'a',role:'assistant',content:'answer',status:'completed'};
    await writeFile(path,JSON.stringify(user)+'\n{"type":');
    for(const name of ['UserPromptSubmit','Stop','SessionEnd'])
        await service.recoverTrace(await normalizeHook('workbuddy',{...identity,hook_event_name:name,...(name==='Stop'?{last_assistant_message:'answer'}:{})}));
    assert.equal(store.batches().length,0);
    await writeFile(path,JSON.stringify(user)+'\n'+JSON.stringify(answer)+'\n'+JSON.stringify({type:'acp-terminal-state',requestId:'t',parentId:'a',stopReason:'end_turn',timestamp})+'\n');
    await service['capture']();
    store.preparePendingUploads();
    assert.deepEqual(store.batches().map(b=>b.messages.map(m=>m.id)),[['q','a']]);
    assert.deepEqual(store.rows('SELECT message FROM diagnostics'),[]);
});

test('WorkBuddy defers an unkeyed prompt until the native request ID arrives',async t=>{
    const f=await fixture(t);
    const user={...f.user,providerData:{}};
    await f.write(user);
    await f.hook('UserPromptSubmit',{prompt:'question'});
    await f.write(f.user,f.answer,f.end);
    await f.hook('Stop');
    assert.deepEqual(f.messages().map(m=>m.id),['u','a']);
    assert.deepEqual(f.store.rows('SELECT nativeKey FROM turns').map(r=>r.nativeKey),['t']);
    assert.equal(f.batches().length,1);
});

test('WorkBuddy waits for tool results and the exact terminal, even with usage and matching Stop text',async t=>{
    const f=await fixture(t);
    const call={type:'function_call',callId:'c',name:'run',id:'call',timestamp:f.user.timestamp};
    const result={type:'function_call_result',callId:'c',output:'ok',id:'result',timestamp:f.user.timestamp};
    const answer={...f.answer,providerData:{conversationRequestId:'t',usage:{output_tokens:3}}};
    await f.write(f.user,call,answer);
    await f.hook('Stop');
    assert.deepEqual(f.batches(),[]);
    await f.write(f.user,call,result,answer);
    await f.hook('Stop',{last_assistant_message:'answer'});
    assert.deepEqual(f.batches(),[]);
    await f.write(f.user,call,result,answer,f.end);
    await f.hook('SessionEnd');
    assert.deepEqual(f.batches().map(b=>b.map((m:any)=>m.role)),[['user','assistant','tool','assistant']]);
});

test('WorkBuddy background replay uses the same source IDs for unkeyed tool records',async t=>{
    const f=await fixture(t);
    const call={type:'function_call',callId:'c',name:'run',id:'call',timestamp:f.user.timestamp,providerData:{}};
    const result={type:'function_call_result',callId:'c',output:'ok',id:'result',timestamp:f.user.timestamp,providerData:{}};
    await f.write(f.user,call,result);
    await f.hook('Stop',{last_assistant_message:'answer'});
    await f.write(f.user,call,result,f.answer,f.end);
    await f.history.recoverNative(true);
    assert.equal(f.batches().length,0);
    const providerData={conversationRequestId:'t'};
    await f.write(f.user,{...call,providerData},{...result,providerData},f.answer,f.end);
    await f.history.recoverNative(true);
    f.store.preparePendingUploads();
    assert.equal(f.batches().length,1);
    await f.hook('SessionEnd');
    assert.equal(f.messages().length,4);
    assert.equal(f.batches().length,1);
});

test('WorkBuddy updates an incomplete native message in place before sending',async t=>{
    const f=await fixture(t);
    await f.write(f.user,{...f.answer,status:'incomplete',content:'ans'});
    await f.hook('Stop',{last_assistant_message:'answer'});
    assert.equal(f.batches().length,0);
    await f.write(f.user,f.answer,f.end);
    await f.hook('SessionEnd');
    assert.deepEqual(f.messages().map(m=>m.content),['question','answer']);
    assert.equal(f.batches().length,1);
});

test('WorkBuddy keeps a late failure out of the retry queue',async t=>{
    const f=await fixture(t);
    await f.write(f.user);
    await f.hook('Stop');
    await f.write(f.user,{...f.answer,status:'incomplete'},{...f.end,stopReason:'interrupted'});
    await f.history.recoverNative(true);
    assert.equal(f.store.row('SELECT outcome FROM local_turn_state')?.outcome,'interrupted');
    assert.deepEqual(f.batches(),[]);
});

test('WorkBuddy requires a native terminal for both live and history, even after a new prompt',async t=>{
    const f=await fixture(t);
    const user2={...f.user,id:'u2',providerData:{startsNewUserRequest:true,conversationRequestId:'two'}};
    await f.write(f.user,f.answer,user2);
    await f.hook('Stop',{last_assistant_message:'answer'});
    await f.hook('SessionEnd',{generation_id:undefined});
    assert.deepEqual(f.batches(),[]);
    const selected=await f.history.selectTurns(f.scopeId,new Date(f.user.timestamp).toISOString(),new Date(Date.now()+1000).toISOString(),10);
    assert.deepEqual(selected.turns,[]);
});

test('WorkBuddy deduplicates appended versions on background and live replay',async t=>{
    const f=await fixture(t);
    await f.hook('UserPromptSubmit',{prompt:'question'});
    await f.hook('Stop',{last_assistant_message:'answer'});
    const partial={...f.answer,status:'incomplete',content:'ans'};
    await f.write(f.user,partial,f.answer,f.answer,f.end);
    await f.history.recoverNative(true);
    f.store.preparePendingUploads();
    assert.deepEqual(f.batches().map(b=>b.map((m:any)=>m.content)),[['question','answer']]);
    f.store.db.exec('UPDATE batches SET uploaded=1,attempts=1');
    await f.hook('SessionEnd',{generation_id:undefined});
    assert.deepEqual(f.store.rows('SELECT sourceId FROM traces ORDER BY id').map(r=>r.sourceId),['workbuddy:s:message:u','workbuddy:s:message:a']);
    assert.deepEqual(f.store.rows('SELECT * FROM diagnostics'),[]);
});

test('WorkBuddy ignores mismatched hook IDs and never infers a native request from an open turn',async t=>{
    const f=await fixture(t);
    await f.hook('UserPromptSubmit',{prompt:'question',prompt_id:'wrong'});
    await f.write({...f.user,providerData:{}});
    await f.hook('SessionEnd',{generation_id:undefined});
    assert.deepEqual(f.messages(),[]);
    await f.write(f.user,{...f.answer,providerData:{conversationRequestId:'other'}},f.end);
    await f.hook('Stop');
    assert.deepEqual(f.batches(),[]);
    await f.write(f.user,f.answer,f.end);
    await f.hook('SessionEnd',{generation_id:undefined});
    assert.deepEqual(f.store.rows('SELECT nativeKey FROM turns').map(r=>r.nativeKey),['t']);
    assert.deepEqual(f.messages().map(m=>m.id),['u','a']);
});

test('WorkBuddy refuses legacy events, mismatched terminals and fallback identity',async t=>{
    const f=await fixture(t);
    for(const bad of [{...f.end,requestId:'other'}, {...f.end,parentId:'no'}]){
        await f.write(f.user,f.answer,bad);
        await f.hook('Stop',{last_assistant_message:'answer'});
        assert.deepEqual(f.batches(),[]);
    }
    await f.write(f.user,{...f.answer,id:undefined},f.end);
    await f.hook('Stop');
    assert.deepEqual(f.batches(),[]);
    const event=await normalizeHook('workbuddy',{session_id:'s',cwd:'/project',hook_event_name:'UserPromptSubmit',prompt_id:'fake'});
    assert.equal(event.turnKey,undefined);
    assert.equal(event.nativeTurnId,undefined);
});

// 5.13.1 writes an incomplete result with an explicit error even when the agent
// handles the failure, continues the task and finishes with end_turn.
for (const route of ['live','recovery','history']) test('WorkBuddy preserves handled tool failures during '+route,async t=>{
    const f=await fixture(t);
    const timestamp=f.user.timestamp;
    const tools=route==='live' ? ['DeferExecuteTool','DeferExecuteTool'] : ['Read'];
    const rows=tools.flatMap((name,i)=>[
        {type:'function_call',id:'call'+i,callId:'c'+i,name,timestamp},
        {type:'function_call_result',id:'result'+i,callId:'c'+i,name,timestamp,status:'incomplete',
            output:{type:'text',text:'Error: unavailable'},providerData:{conversationRequestId:'t',toolResult:{error:'unavailable'}}}
    ]);
    if (route==='live') {
        await f.write(f.user,rows[0]!,{...rows[1],output:'partial',providerData:{conversationRequestId:'t'}});
        await f.hook('Stop');
        assert.deepEqual(f.batches(),[]);
    }
    await f.write(f.user,...rows,f.answer,f.end);
    if (route==='live') await f.hook('SessionEnd');
    if (route==='recovery') {
        t.mock.timers.enable({apis:['Date'],now:f.end.timestamp});
        await f.history.recoverNative();
        f.store.preparePendingUploads();
    }
    if (route==='history') {
        const until=new Date(Date.now()+1000).toISOString();
        const selected=await f.history.selectTurns(f.scopeId,new Date(timestamp).toISOString(),until,1);
        assert.equal(selected.turns.length,1);
        const result=await f.history.materializeSelected(f.scopeId,selected.turns,until);
        assert.equal(result.records.length,rows.length+2);
    }
    const messages=f.messages();
    assert.equal(messages.length,rows.length+2);
    assert.equal(messages.at(-1).id,'a');
    const errors=messages.filter(m=>m.role==='tool');
    assert.equal(errors.length,tools.length);
    for (const m of errors) {
        assert.equal(m.isError,true);
        assert.equal(m.chat_time,new Date(timestamp).toISOString());
        assert.equal(JSON.parse(m.content).text,'Error: unavailable');
    }
    await f.hook('Stop');
    await f.history.recoverNative();
    assert.deepEqual(f.messages(),messages);
    if (route!=='history') assert.deepEqual(f.batches().map(b=>b.filter((m:any)=>m.id==='a').length),[1]);
});

test('WorkBuddy requires a real error result, a matching call and a successful terminal',async t=>{
    const f=await fixture(t);
    const call={type:'function_call',id:'call',callId:'c',name:'Read',timestamp:f.user.timestamp};
    const result={type:'function_call_result',id:'result',callId:'c',status:'incomplete',timestamp:f.user.timestamp,
        output:{type:'text',text:'Error: unavailable'},providerData:{conversationRequestId:'t',toolResult:{error:'unavailable'}}};
    for (const rows of [
        [call,{...result,output:undefined},f.answer,f.end],
        [call,{...result,timestamp:undefined},f.answer,f.end],
        [call,{...result,providerData:{conversationRequestId:'t',toolResult:{error:' '}}},f.answer,f.end],
        [result,f.answer,f.end],
        [call,result,{...f.answer,status:'incomplete'},f.end],
        [call,result,f.answer],
        [call,result,f.answer,{...f.end,stopReason:'error'}]
    ]) {
        await f.write(f.user,...rows);
        await f.hook('Stop');
        assert.deepEqual(f.batches(),[]);
    }
});

test('WorkBuddy retries a future terminal without another file write',async t=>{
    const f=await fixture(t);
    await f.hook('Stop');
    const future=Date.now()+60_000;
    await f.write(f.user,f.answer,{...f.end,timestamp:future});
    await f.history.recoverNative(true);
    f.store.preparePendingUploads();
    assert.deepEqual(f.batches(),[]);
    t.mock.timers.enable({apis:['Date'],now:future});
    await f.history.recoverNative(true);
    f.store.preparePendingUploads();
    assert.deepEqual(f.batches().map(b=>b.map((m:any)=>m.id)),[['u','a']]);
});

test('WorkBuddy does not move a saved native source to a different request on replay',async t=>{
    const f=await fixture(t);
    await f.write(f.user,f.answer,f.end);
    await f.hook('Stop');
    const providerData={conversationRequestId:'other'};
    await f.write({...f.user,providerData:{...providerData,startsNewUserRequest:true}},
        {...f.answer,providerData},{...f.end,requestId:'other'});
    await f.hook('SessionEnd');
    await f.history.recoverNative();
    assert.deepEqual(f.store.rows('SELECT DISTINCT nativeKey FROM traces JOIN turns ON turns.id=traces.conversationId').map(r=>r.nativeKey),['t']);
    assert.equal(f.messages().length,2);
    assert.equal(f.batches().length,1);
    const until=new Date(Date.now()+1000).toISOString();
    const selected=await f.history.selectTurns(f.scopeId,new Date(f.user.timestamp).toISOString(),until,1);
    const imported=await f.history.materializeSelected(f.scopeId,selected.turns,until);
    assert.deepEqual(imported.records,[]);
});

test('WorkBuddy waits for an incomplete tool result and preserves a shared native message ID',async t=>{
    const f=await fixture(t);
    const call={type:'function_call',id:'a',callId:'c',name:'run',timestamp:f.user.timestamp};
    const result={type:'function_call_result',id:'r',callId:'c',output:'partial',status:'incomplete',timestamp:f.user.timestamp};
    await f.write(f.user,call,result,f.answer,f.end);
    await f.hook('Stop');
    assert.deepEqual(f.batches(),[]);
    await f.write(f.user,call,result,{...result,status:'completed',output:'done'},f.answer,f.end);
    await f.hook('SessionEnd');
    assert.deepEqual(f.messages().map(m=>m.content),['question','','done','answer']);
    assert.equal(f.batches().length,1);
});

test('WorkBuddy ignores untimed reasoning before validating the native request, replay and Stop',async t=>{
    const f=await fixture(t);
    const reason={type:'reasoning',id:'r',providerData:{},rawContent:'PRIVATE_REASONING_MARKER'};
    await f.write(f.user,reason,{...f.answer,reasoning_content:reason.rawContent},f.end);
    await f.hook('Stop',{last_assistant_message:'answer'});
    await f.hook('Stop',{last_assistant_message:'answer'});
    await f.history.recoverNative(true);
    assert.deepEqual(f.messages().map(m=>[m.id,m.chat_time]),[['u',new Date(f.user.timestamp).toISOString()],['a',new Date(f.answer.timestamp).toISOString()]]);
    assert.deepEqual(f.batches(),[f.messages()]);
    const session=f.store.row('SELECT id FROM sessions')!;
    assert.doesNotMatch(JSON.stringify(f.store.sessionDetail(String(session.id),1,10,'turn')),/PRIVATE_REASONING_MARKER/);
});

test('new WorkBuddy history imports drop reasoning before computing time and identity evidence',async t=>{
    const f=await fixture(t);
    await f.write(f.user,{type:'reasoning',id:'r',content:'PRIVATE_REASONING_MARKER'},f.answer,f.end);
    const until=new Date(Date.now()+1000).toISOString();
    const selected=await f.history.selectTurns(f.scopeId,new Date(f.user.timestamp).toISOString(),until,1);
    assert.equal(selected.turns.length,1);
    const imported=await f.history.materializeSelected(f.scopeId,selected.turns,until);
    assert.equal(imported.records.length,2);
    assert.deepEqual(f.messages().map(m=>m.id),['u','a']);
    assert.doesNotMatch(JSON.stringify(f.store.rows('SELECT raw,message FROM traces')),/PRIVATE_REASONING_MARKER/);
});
