import assert from 'node:assert/strict';
import test from 'node:test';
import { appendFile, mkdir, mkdtemp, readFile, readdir, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { codexProject, Store } from '../helpers/configured-service.ts';
import { profiles } from '../../src/adapters/registry.ts';
import { normalizeTaskTrace } from '../../src/adapters/_shared/task-trace.ts';
import { stageCapture } from '../../src/adapters/_shared/capture-inbox.ts';
import { readCodexRollout } from '../../src/adapters/codex-cli/rollout.ts';
import { parseTurn } from '../../src/adapters/cursor-cli/turn-transcript.ts';
import { filterUploadTraces } from '../../src/storage/upload-filter.ts';
import { captureGap } from '../../src/storage/turn-capture.ts';
import { messageRequest } from '../../src/cloud/upload.ts';
import type { Message } from '../../src/adapters/types.ts';

const time = '2026-01-01T00:00:00.000Z';
const marker = 'PRIVATE_REASONING_MARKER';
const hidden = { type: 'thinking', thinking: marker };
const answer = { type: 'text', text: 'answer' };
const business = { thinking: 'input', reasoning: 'output', summary: 'report' };
const call = { type: 'tool_use', id: 'c', name: 'save', input: business };
const mixed = { role: 'assistant', id: 'a', chat_time: time, reasoning_content: marker,
  thinking: marker, reasoning: marker, reasoningText: marker, reasoningOpaque: marker,
  content: [hidden, { type:'reasoning', text:marker }, { type:'reasoning_summary_text', text:marker },
    {type:'redacted_thinking'}, {type:'text',thought:true,text:marker}, answer, call] };
function input(message: Message) {
  return {sourceId:'native', nativeTurnId:'t', raw:{type:'message',message},message};
}
for (const {id} of profiles) test(id+' drops structured reasoning before persistence while retaining tool data and clocks',()=>{
  const original = structuredClone(mixed);
  const record = normalizeTaskTrace(id,input(mixed))!;
  assert.doesNotMatch(JSON.stringify(record),/PRIVATE_REASONING_MARKER/);
  assert.deepEqual(record.message?.content,[answer,call]);
  assert.equal(record.message?.chat_time,time);
  assert.equal(record.message?.id,'a');
  assert.deepEqual(normalizeTaskTrace(id,record),record);
  const upload = filterUploadTraces([record],id).map(r=>r.message!);
  const wire = messageRequest('u',{id:'s',agentType:id},'space',upload).messages;
  assert.equal(wire.length,1);
  assert.doesNotMatch(JSON.stringify(wire),/PRIVATE_REASONING_MARKER/);
  assert.match(JSON.stringify(wire),/report/);
  assert.deepEqual(mixed,original);
  for (const message of [{content:[hidden]}, {content:'',thinking:marker}, {content:marker,phase:'analysis'},
    {content:marker,channel:'analysis'}, {content:[{type:'reasoning_text',text:marker}],tool_calls:[]}])
    assert.equal(normalizeTaskTrace(id,input({role:'assistant',...message})),undefined);
});

test('commentary survives but cannot close a turn, and business data remains opaque',()=>{
  const user = {role:'user',content:JSON.stringify(business)};
  const progress = {role:'assistant',phase:'commentary',content:'checking'};
  const tool = {role:'tool',tool_call_id:'c',content:[hidden,business]};
  for (const m of [user,progress,tool,{role:'assistant',content:'<think>example</think>',summary:'business'}])
    assert.deepEqual(normalizeTaskTrace('claude-code',input(m))?.message,m);
  assert.equal(captureGap([user,progress]),'missing_assistant');
  assert.equal(captureGap([user,{role:'assistant',phase:'analysis',content:marker}]),'missing_assistant');
  assert.equal(captureGap([user,progress,{role:'assistant',content:'done'}]),null);
});

test('Cursor preserves original part IDs across removed reasoning',()=>{
  const rows = [{role:'user',content:'q'},{role:'assistant',id:'a',thinking:marker,content:[hidden,answer]}, {type:'turn_ended'}];
  const turn=parseTurn(Buffer.from(rows.map(r=>JSON.stringify(r)).join('\n')),0,
    {nativeTurnId:'t',nativeSessionId:'s',submittedAt:time},{role:'user',content:'q'},false);
  assert.equal(turn.kind,'parsed');
  assert.deepEqual(turn.records.map(r=>r.message?.id),['a:part:1']);
  assert.deepEqual(turn.prose,['answer']);
  assert.doesNotMatch(JSON.stringify(turn.records),/PRIVATE_REASONING_MARKER/);
});

test('inbox contains only cleaned task evidence',async t=>{
  const home=await mkdtemp(join(tmpdir(),'reasoning-inbox-'));
  t.after(()=>rm(home,{recursive:true,force:true}));
  const dir=join(home,'.memos-project-memory');
  await mkdir(join(dir,'adapters'),{recursive:true});
  await writeFile(join(dir,'adapters','pi.json'),JSON.stringify({installedAt:time}));
  await stageCapture({agentType:'pi',cwd:home,event:'trace-available',nativeSessionId:'s',
    records:[input(mixed),input({role:'assistant',content:[hidden]})]},dir,home);
  const inbox=join(dir,'capture-inbox');
  const body=await readFile(join(inbox,(await readdir(inbox))[0]!),'utf8');
  assert.doesNotMatch(body,/PRIVATE_REASONING_MARKER/);
  assert.deepEqual(JSON.parse(body).event.records.map((r:any)=>r.message.content),[[answer,call]]);
});

test('Codex filters summaries before buffering, checkpoints and incremental replay',async t=>{
  const home=await mkdtemp(join(tmpdir(),'reasoning-codex-'));
  t.after(()=>rm(home,{recursive:true,force:true}));
  const path=join(home,'rollout.jsonl');
  const line=(type:string,payload:object)=>JSON.stringify({timestamp:time,type,payload})+'\n';
  const reasoning={type:'reasoning',summary:[{type:'summary_text',text:marker}]};
  await writeFile(path,line('session_meta',{id:'s',cwd:home,source:'cli'})+line('response_item',reasoning));
  const first=await readCodexRollout(path);
  assert.equal(first.state.parser.pending.length,0);
  assert.doesNotMatch(JSON.stringify(first),/PRIVATE_REASONING_MARKER/);
  await appendFile(path,line('event_msg',{type:'task_started',turn_id:'t'})+
    line('response_item',{type:'message',role:'user',content:'q'})+
    line('event_msg',{type:'item_completed',item:{...reasoning,type:'Reasoning'}})+
    line('response_item',{type:'message',role:'assistant',phase:'commentary',content:'progress'})+
    line('response_item',{type:'message',role:'assistant',channel:'analysis',content:marker})+
    line('response_item',{type:'message',role:'assistant',phase:'final_answer',content:[hidden,answer]})+
    line('event_msg',{type:'task_complete',turn_id:'t'}));
  const next=await readCodexRollout(path,first.state);
  assert.doesNotMatch(JSON.stringify(next),/PRIVATE_REASONING_MARKER/);
  assert.deepEqual(next.snapshot.turns[0]!.records.map(r=>[r.sourceOrdinal,r.message.phase,r.message.content]),
    [[4,undefined,'q'],[6,'commentary','progress'],[8,'final_answer',[answer]]]);
  assert.deepEqual(next.snapshot.turns[0]!.gaps,[]);
  assert.deepEqual((await readCodexRollout(path,next.state)).snapshot,next.snapshot);
});

// Exercise the common store boundary separately from each host's native event fixtures.
for (const {id:agentType} of profiles) test(agentType+' shared capture keeps two identical turns and deduplicates each replay',t=>{
  const store=new Store(':memory:');
  t.after(()=>store.close());
  const cwd='/fixture';
  const nativeProject = agentType === 'codex-cli' ? codexProject(store, cwd, ['s'], 'P') : undefined;
  store.bindProject('P',cwd,'space','http://fixture',agentType, '', false, nativeProject);
  const session=store.registerSession({agentType,nativeSessionId:'s',cwd});
  const start=Date.now()+1000;
  const clock=(round:number,index:number)=>new Date(start+round*100+index).toISOString();
  for(let round=1;round<=2;round++){
    const key='turn'+round;
    const rows=[
      {role:'user',source:{kind:'user'},content:'same question'},
      {role:'assistant',content:[hidden]},
      {role:'assistant',phase:'commentary',content:'checking'},
      {role:'assistant',thinking:marker,content:'same answer'},
    ].map((m,i)=>{
      const message={...m,id:key+'-'+i,chat_time:clock(round,i)};
      return {sourceId:message.id,nativeTurnId:key,message,raw:{type:'message',id:message.id,
        status:'completed',...(i===3 && agentType==='workbuddy'?{workBuddyEnd:'final'}:{}),message}};
    });
    store.startTurn(session.id,key,true);
    store.capture(session.id,rows);
    store.capture(session.id,rows);
    store.finalizeTurn(session.id,key);
    store.preparePendingUploads();
  }
  const traces=store.rows('SELECT raw,message,conversationId FROM traces ORDER BY id');
  const batches=store.batches();
  assert.equal(traces.length,6);
  assert.equal(new Set(traces.map(row=>row.conversationId)).size,2);
  assert.equal(batches.length,2);
  for (const [index,batch] of batches.entries()){
    const wire=messageRequest('test',session,'space',batch.messages);
    assert.deepEqual(wire.messages.map(m=>m.content),['same question','checking','same answer']);
    assert.deepEqual(wire.messages.map(m=>m.chat_time),[0,2,3].map(i=>clock(index+1,i)));
  }
  assert.doesNotMatch(JSON.stringify([traces,batches,store.sessionDetail(session.id,1,10,'turn')]),/PRIVATE_REASONING_MARKER/);
});
