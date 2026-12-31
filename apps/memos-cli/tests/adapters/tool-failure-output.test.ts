import assert from 'node:assert/strict';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test, { type TestContext } from 'node:test';
import { normalizeHook } from '../../src/adapters/_shared/hooks.ts';
import { normalizeTaskTrace } from '../../src/adapters/_shared/task-trace.ts';
import { createHooks } from '../../src/adapters/opencode-v1/extension/index.ts';
import type { AgentEvent, TraceInput } from '../../src/adapters/types.ts';
import { Store } from '../../src/storage/store.ts';

const time = (i:number) => new Date(Date.parse('2026-12-01T12:34:00Z')+i*1000).toISOString();
const display = (text:string) => [{type:'content',content:{type:'text',text}}];

function fixture(t:TestContext, agentType:string) {
  const home = mkdtempSync(join(tmpdir(),'tool-output-'));
  const store = new Store(':memory:',undefined,home);
  t.after(()=>{ store.close(); rmSync(home,{recursive:true,force:true}); });
  const session = store.registerSession({agentType,nativeSessionId:'s',cwd:home});
  const project = (rows:TraceInput[]) => store.uploadTraces(session.id,rows.flatMap(row=>normalizeTaskTrace(agentType,row)??[])).map(r=>r.message!);
  async function stop(rows:unknown[]) {
    const path=join(home,'session.jsonl');
    writeFileSync(path,rows.map((row,i)=>JSON.stringify({id:'row'+i,timestamp:time(i),...row as object})).join('\n'));
    const event=await normalizeHook(agentType,{session_id:'s',cwd:home,transcript_path:path},{event:'Stop',env:{HOME:home}});
    return project(event.records!);
  }
  return {home,project,stop};
}

for(const agentType of ['opencode-v1','kilo-cli']) test(agentType+' failure keeps only the native output preview with the error',async t=>{
  const {home,project}=fixture(t,agentType);
  const user={info:{role:'user',id:'u',time:{created:time(0)}},parts:[{type:'text',text:'request'}]};
  const cases=[
    {status:'error',error:'interrupted',metadata:{output:'preview',interrupted:true,private:'do-not-copy'}},
    {status:'error',error:'no output',metadata:{output:''}},
    {status:'error',error:'no preview',metadata:{output:{private:'do-not-copy'}}},
    {status:'completed',output:'final',metadata:{output:'old-preview'}},
  ];
  const assistant={info:{role:'assistant',id:'a',parentID:'u'},parts:cases.map((state,i)=>({
    type:'tool',callID:'c'+i,tool:'bash',state:{...state,input:{},time:{start:time(1+2*i),end:time(2+2*i)}},
  }))};
  const events:AgentEvent[]=[];
  const hooks=await createHooks({directory:home,client:{session:{messages:async()=>({data:[user,assistant]})}}},async e=>{
    events.push(e);return {sessionId:'s',conversationId:'u',context:'',overview:''};
  },agentType);
  await hooks['chat.message']({sessionID:'s'},{message:user.info,parts:user.parts});
  await hooks.event({event:{type:'session.idle',properties:{sessionID:'s'}}});
  const records=events.flatMap(e=>e.records??[]).filter(r=>r.message?.role!=='user');
  const messages=project(records), results=messages.filter(m=>m.role==='tool');
  assert.equal(messages.flatMap(m=>m.tool_calls??[]).length,4);
  assert.deepEqual(results.map(m=>[m.tool_call_id,m.chat_time]),cases.map((_,i)=>['c'+i,time(2+2*i)]));
  assert.deepEqual(JSON.parse(String(results[0].content)),{is_error:true,content:{error:'interrupted',output:'preview'}});
  assert.deepEqual(JSON.parse(String(results[1].content)),{is_error:true,content:'no output'});
  assert.deepEqual(JSON.parse(String(results[2].content)),{is_error:true,content:'no preview'});
  assert.equal(results[3].content,'final');
  assert.doesNotMatch(JSON.stringify(records),/do-not-copy|old-preview/);
});

const acp=(toolCallId:string, fields:object, start=false)=>({method:'session/update',params:{sessionId:'s',
  update:{sessionUpdate:start?'tool_call':'tool_call_update',toolCallId,...fields}}});
const begin=(id:string)=>acp(id,{title:'read',status:'pending',rawInput:{}},true);

test('ACP output patches survive status-only completion or failure, scoped to the call',async t=>{
  const {stop}=fixture(t,'grok-build');
  const messages=await stop([
    begin('a'),begin('b'),acp('a',{status:'in_progress',content:display('first')}),
    acp('b',{rawOutput:{stdout:'partial'}}),acp('a',{content:display('latest')}),
    acp('a',{rawInput:{file:'a'}}),acp('b',{status:'failed'}),acp('a',{status:'completed'}),
  ]);
  assert.deepEqual(messages.map(m=>m.role),['assistant','assistant','tool','tool']);
  assert.deepEqual(messages.map(m=>m.chat_time),[0,1,6,7].map(time));
  assert.match(JSON.stringify(messages[0].tool_calls),/file/);
  assert.deepEqual(JSON.parse(String(messages[2].content)),{is_error:true,content:JSON.stringify({stdout:'partial'})});
  assert.deepEqual(JSON.parse(String(messages[3].content)),display('latest'));
});

test('ACP replaces snapshots once and takes the clock of the terminal revision that supplied the result',async t=>{
  const {stop}=fixture(t,'grok-build');
  const messages=await stop([begin('a'),acp('a',{rawOutput:'progress'}),acp('a',{status:'completed',rawOutput:'older'}),
    acp('a',{status:'failed',rawOutput:'final'}),acp('a',{status:'failed'}),begin('b'),acp('b',{status:'in_progress',content:display('running')})]);
  const results=messages.filter(m=>m.role==='tool');
  assert.equal(results.length,1);
  assert.deepEqual(JSON.parse(String(results[0].content)),{is_error:true,content:'final'});
  assert.equal(results[0].chat_time,time(3));
});

test('ACP latest terminal data wins over earlier output without dropping a status-only failure',async t=>{
  const {stop}=fixture(t,'grok-build');
  const messages=await stop([begin('a'),acp('a',{rawOutput:'progress'}),acp('a',{status:'completed',rawOutput:'done',content:display('display')}),
    acp('a',{status:'failed'})]);
  assert.equal(messages.length,2);
  assert.deepEqual(JSON.parse(String(messages[1].content)),{is_error:true,content:'done'});
  assert.equal(messages[1].chat_time,time(3));
});

test('Grok 2.x assistant snapshots still deduplicate calls and keep later prose and standalone Hook results',async t=>{
  const {stop,project,home}=fixture(t,'grok-build');
  const block={type:'tool_use',id:'c',name:'read',input:{}};
  const messages=await stop([[block],[block,{type:'text',text:'added'}]].map(content=>({role:'assistant',message:{role:'assistant',content}})));
  assert.equal(messages.flatMap(m=>m.tool_calls??[]).length,1);
  assert.equal(messages.at(-1)?.content,'added');
  for(const [event,extra,expected] of [['PostToolUse',{toolResult:'finished'},'finished'],
    ['PostToolUseFailure',{errorMessage:'interrupted'},JSON.stringify({is_error:true,content:'interrupted'})]] as const){
    const e=await normalizeHook('grok-build',{sessionId:'s',cwd:home,toolUseId:'c',timestamp:time(3),...extra},{event,env:{HOME:home}});
    const output=project(e.records!);
    assert.deepEqual(output.map(m=>[m.role,m.tool_call_id,m.content,m.chat_time]),[['tool','c',expected,time(3)]]);
  }
});


test('ACP late field patches retain the terminal clock and an identical call ID in another turn starts empty',async t=>{
  const {stop}=fixture(t,'grok-build');
  const turn=(id:string)=>({turn_id:id,message:{role:'user',content:'turn '+id}});
  const messages=await stop([
    turn('one'),begin('a'),acp('a',{status:'failed'}),acp('a',{rawOutput:'reported late'}),
    turn('two'),begin('a'),acp('a',{status:'completed'}),
  ]);
  const results=messages.filter(m=>m.role==='tool');
  assert.equal(results.length,2);
  assert.deepEqual(JSON.parse(String(results[0].content)),{is_error:true,content:'reported late'});
  assert.equal(results[0].chat_time,time(2));
  assert.equal(results[1].content,'');
  assert.equal(results[1].chat_time,time(6));
});

test('ACP retains falsy JSON results and ignores identical terminal replays',async t=>{
  const {stop}=fixture(t,'grok-build');
  const messages=await stop([begin('a'),acp('a',{rawOutput:0}),acp('a',{status:'completed'}),
    begin('b'),acp('b',{status:'completed',rawOutput:false}),acp('b',{status:'completed',rawOutput:false})]);
  assert.deepEqual(messages.filter(m=>m.role==='tool').map(m=>[m.content,m.chat_time]),[['0',time(2)],['false',time(4)]]);
});
