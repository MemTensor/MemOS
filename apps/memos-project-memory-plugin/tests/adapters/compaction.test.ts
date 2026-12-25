import assert from 'node:assert/strict';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { normalizeHook, processHook } from '../../src/adapters/_shared/hooks.ts';
import { parseTurn } from '../../src/adapters/cursor-cli/turn-transcript.ts';
import { normalizeTaskTrace } from '../../src/adapters/_shared/task-trace.ts';
import { Store } from '../helpers/configured-service.ts';
import { captureGap, captureTurn } from '../../src/storage/turn-capture.ts';

const question = {role:'user',content:'<summary>quoted by the user</summary>'};
const answer = {role:'assistant',content:'real answer'};
const internal = {role:'user',content:'PRIVATE_COMPACTION'};
const hook = {session_id:'s',cwd:'/project',hook_event_name:'Stop'};
const summary = {type:'message',...internal,providerData:{isCompactInternal:true,isSummary:false}};

test('internal records cannot satisfy either side of captureGap, even with a pre-parsed message', () => {
  for (const [agent,raw] of [
    ['claude-code',{type:'user',isCompactSummary:true,message:internal}],
    ['claude-code',{type:'api-request-blob',message:internal}],
    ['workbuddy',summary], ['codebuddy-cli',summary],
    ['codebuddy-cli',{type:'message',...internal,providerData:{isManualCompactCommand:true,startsNewUserRequest:false}}],
    ['kimi-code',{type:'message',message:{...internal,origin:{kind:'compaction_summary'}}}],
    ['kimi-code',{type:'message',message:{...internal,origin:{kind:'injection',variant:'compaction_continuation'}}}],
    ['qwen-code',{type:'system',subtype:'chat_compression',message:internal}],
    ['grok-build',{type:'system',subtype:'compact_boundary',message:internal}],
  ] as const) {
    const record = normalizeTaskTrace(agent,{sourceId:'s',raw,message:internal});
    assert.equal(captureGap([...(record?.message?[record.message]:[]),answer]),'missing_user',agent);
    assert.equal(normalizeTaskTrace(agent,{sourceId:'q',raw:{type:'user',message:question}})?.message?.content,question.content);
  }
  const r=normalizeTaskTrace('codebuddy-cli',{sourceId:'s',raw:{...summary,role:'assistant',providerData:{isCompactInternal:true,isSummary:true}}});
  assert.equal(captureGap([question,...(r?.message?[r.message]:[])]),'missing_assistant');
  for(const raw of [
    {...summary,providerData:{startsNewUserRequest:true,isCompactInternal:true}},
    {...summary,providerData:{isSummary:true}},
    {...summary,providerData:{isPtlRecovery:true,isCompactInternal:true}},
  ]) assert.equal(normalizeTaskTrace('codebuddy-cli',{sourceId:'u',raw})?.message?.content,internal.content);
});

test('compact notifications keep transcript increments without synthesizing an answer or borrowing the hook ID', async t => {
  const dir=await mkdtemp(join(tmpdir(),'memos-compact-'));
  t.after(()=>rm(dir,{recursive:true,force:true}));
  const path=join(dir,'session.jsonl');
  await writeFile(path,JSON.stringify({type:'message',id:'q',message:question})+'\n');
  for(const [agent,name] of [['codebuddy-cli','PostCompact'],['devin-cli','PostCompaction'],['qwen-code','PreCompact'],['cursor-cli','preCompact']] as const) {
    const event=await normalizeHook(agent,{...hook,hook_event_name:name,transcript_path:path,prompt_id:'compact',
      text:internal.content,displayed_text:internal.content,last_assistant_message:internal.content});
    assert.equal(JSON.stringify(event).includes(internal.content),false,agent);
    assert.equal(event.records?.length,agent==='cursor-cli'?0:1);
    assert.notEqual(event.records?.[0]?.nativeTurnId,'compact');
    assert.equal(captureGap([question,...(event.records??[]).flatMap(r=>r.message??[])]),'missing_assistant');
  }
});

test('WorkBuddy removes internal records before attribution and keeps a unique request owner',async t=>{
  const dir=await mkdtemp(join(tmpdir(),'memos-workbuddy-'));
  t.after(()=>rm(dir,{recursive:true,force:true}));
  const path=join(dir,'s.jsonl');
  await writeFile(path,[
    {type:'message',id:'q',sessionId:'s',...question,timestamp:Date.now(),providerData:{startsNewUserRequest:true,conversationRequestId:'real'}},
    {...summary,turn_id:'wrong'},
    {type:'message',id:'a',sessionId:'s',...answer,timestamp:Date.now(),providerData:{conversationRequestId:'real'}},
  ].map(row=>JSON.stringify(row)).join('\n')+'\n');
  const event=await normalizeHook('workbuddy',{...hook,transcript_path:path});
  assert.deepEqual(event.records?.filter(r=>r.message).map(r=>[r.nativeTurnId,r.message!.content]),[['real',question.content],['real',answer.content]]);
  const conflict=await normalizeHook('workbuddy',{...hook,transcript_path:path,generation_id:'other'});
  assert.deepEqual(conflict.records?.filter(r=>r.message),[]);
});

test('an explicitly internal submission cannot open a turn or retrieve memory',async()=>{
  let count=0;
  await processHook('codebuddy-cli',{...hook,...summary,hook_event_name:'UserPromptSubmit',prompt:internal.content},
    {request:async()=>{count++;return {sessionId:'s',conversationId:'x',overview:'',context:''};}});
  assert.equal(count,0);
});

test('CodeBuddy cannot complete a real prompt with a compact callback or a transcript summary',async t=>{
  const dir=await mkdtemp(join(tmpdir(),'memos-compact-live-'));
  const store=new Store(':memory:');
  t.after(async()=>{store.close();await rm(dir,{recursive:true,force:true});});
  store.bindProject('Project',dir,'space','http://fixture','codebuddy-cli');
  const path=join(dir,'s.jsonl'),timestamp=new Date(Date.now()+100).toISOString();
  const send=async(name:string,extra:Record<string,unknown>={})=>{
    const event=await normalizeHook('codebuddy-cli',{...hook,cwd:dir,hook_event_name:name,transcript_path:path,
      prompt_id:'request',timestamp,...extra});
    captureTurn(store,event,true);
  };
  await send('UserPromptSubmit',{prompt:question.content});
  await writeFile(path,JSON.stringify({...summary,role:'assistant',timestamp,providerData:{isCompactInternal:true,isSummary:true}})+'\n');
  await send('PostCompact',{text:internal.content});
  await send('Stop');
  assert.equal(store.row('SELECT gapReason FROM local_turn_state')?.gapReason,'missing_assistant');
  assert.equal(store.batches().length,0);
  await send('Stop',{last_assistant_message:answer.content,message_id:'answer'});
  await send('Stop',{last_assistant_message:answer.content,message_id:'answer'});
  const traces=store.rows('SELECT raw,message FROM traces ORDER BY id');
  assert.equal(store.rows('SELECT id FROM turns').length,1);
  assert.deepEqual(traces.map(r=>JSON.parse(String(r.message))).map(m=>[m.content,m.chat_time]),
    [[question.content,timestamp],[answer.content,timestamp]]);
  assert.equal(store.row('SELECT captureStatus FROM local_turn_state')?.captureStatus,'complete');
  assert.doesNotMatch(JSON.stringify([traces,store.batches(),store.rows('SELECT * FROM pending_fragments')]),/PRIVATE_COMPACTION/);
});

test('Cursor checks native summary metadata before comparing the generation and prompt',()=>{
  const rows=[question,{...internal,generation_id:'another',providerOptions:{cursor:{isSummary:true}}},answer,{type:'turn_ended'}];
  const turn=parseTurn(Buffer.from(rows.map(r=>JSON.stringify(r)).join('\n')+'\n'),0,
    {nativeTurnId:'real',nativeSessionId:'s',submittedAt:'2026-02-01T12:00:00.000Z'},question,false);
  assert.equal(turn.kind,'parsed');
  assert.deepEqual(turn.prose,[answer.content]);
  assert.doesNotMatch(JSON.stringify(turn),/PRIVATE_COMPACTION/);
});

test('WorkBuddy keeps an earlier answer out of the next unanswered turn across compaction and rereads',async t=>{
  const dir=await mkdtemp(join(tmpdir(),'wb-boundary-'));
  const store=new Store(':memory:');
  t.after(async()=>{store.close();await rm(dir,{recursive:true,force:true});});
  store.bindProject('P',dir,'space','http://fixture','workbuddy');
  const path=join(dir,'s.jsonl'), now=Date.now()+100;
  const rows=[
    {id:'u1',role:'user',content:'first',providerData:{startsNewUserRequest:true,conversationRequestId:'t1'}},
    {id:'a1',role:'assistant',content:'first answer',status:'completed',providerData:{conversationRequestId:'t1'}},
    {type:'acp-terminal-state',requestId:'t1',parentId:'a1',stopReason:'end_turn'},
    {...summary,id:'internal',providerData:{...summary.providerData,compactType:'pre-message-auto'}},
    {id:'u2',role:'user',content:'second',providerData:{startsNewUserRequest:true,conversationRequestId:'second'}},
  ];
  await writeFile(path,rows.map((r,i)=>JSON.stringify({type:'message',sessionId:'s',timestamp:now+i,...r})).join('\n')+'\n');
  captureTurn(store,await normalizeHook('workbuddy',{...hook,hook_event_name:'SessionEnd',cwd:dir,transcript_path:path}),true);
  for(let i=0;i<2;i++){
    const event=await normalizeHook('workbuddy',{...hook,cwd:dir,transcript_path:path,generation_id:'second'});
    captureTurn(store,event,true);
  }
  const saved=store.rows("SELECT u.nativeKey,json_extract(t.message,'$.content') AS content,l.gapReason FROM traces t JOIN turns u ON t.conversationId=u.id JOIN local_turn_state l ON l.conversationId=u.id ORDER BY t.id");
  assert.deepEqual(saved.map(r=>[r.content,r.gapReason]),[['first',null],['first answer',null],['second','missing_assistant']]);
  assert.equal(saved[0].nativeKey,saved[1].nativeKey);
  assert.notEqual(saved[0].nativeKey,saved[2].nativeKey);
});

test('WorkBuddy defers the whole ambiguous fragment, including unkeyed tool output, and resumes at the next user',async t=>{
  const dir=await mkdtemp(join(tmpdir(),'wb-conflict-'));
  t.after(()=>rm(dir,{recursive:true,force:true}));
  const path=join(dir,'s.jsonl');
  const rows=[question,summary,{...answer,generation_id:'one'},{type:'function_call_result',callId:'tool',output:'private'},
    {...answer,generation_id:'two'},{type:'message',role:'user',content:'next',timestamp:Date.now(),providerData:{startsNewUserRequest:true,conversationRequestId:'next'}}];
  await writeFile(path,rows.map((r,i)=>JSON.stringify({id:String(i),sessionId:'s',...r})).join('\n')+'\n');
  const e=await normalizeHook('workbuddy',{...hook,transcript_path:path,generation_id:'next'});
  assert.deepEqual(e.records?.filter(r=>r.message).map(r=>r.message!.content),['next']);
});

test('WorkBuddy reuses the same first request when a submit is followed by compaction and a Stop reread',async t=>{
  const dir=await mkdtemp(join(tmpdir(),'wb-reread-')),store=new Store(':memory:');
  t.after(async()=>{store.close();await rm(dir,{recursive:true,force:true});});
  store.bindProject('P',dir,'space','http://fixture','workbuddy');
  const path=join(dir,'s.jsonl'),now=Date.now()+100;
  const rows=[
    {id:'u1',role:'user',content:'first',providerData:{startsNewUserRequest:true,conversationRequestId:'t1'}},
    {id:'a1',role:'assistant',content:'first answer',status:'completed',providerData:{conversationRequestId:'t1'}},
    {type:'acp-terminal-state',requestId:'t1',parentId:'a1',stopReason:'end_turn'},
    {...summary,id:'internal'},
    {id:'u2',role:'user',content:'second',providerData:{startsNewUserRequest:true,conversationRequestId:'t2'}},
    {id:'a2',role:'assistant',content:'second answer',status:'completed',providerData:{conversationRequestId:'t2'}},
    {type:'acp-terminal-state',requestId:'t2',parentId:'a2',stopReason:'end_turn'},
  ];
  const write=(n:number)=>writeFile(path,rows.slice(0,n).map((r,i)=>JSON.stringify({type:'message',sessionId:'s',timestamp:now+i,...r})).join('\n')+'\n');
  const event={...hook,cwd:dir,transcript_path:path,generation_id:'t2'};
  await write(3);
  captureTurn(store,await normalizeHook('workbuddy',{...event,hook_event_name:'UserPromptSubmit',prompt:'second'}),true);
  await write(rows.length);
  captureTurn(store,await normalizeHook('workbuddy',event),true);
  const saved=store.rows("SELECT u.nativeKey,json_extract(t.message,'$.content') AS content FROM traces t JOIN turns u ON t.conversationId=u.id ORDER BY t.id");
  assert.deepEqual(saved.map(r=>[r.nativeKey,r.content]),[['t1','first'],['t1','first answer'],['t2','second'],['t2','second answer']]);
});
