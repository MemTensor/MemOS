import test from 'node:test';
import assert from 'node:assert/strict';
import { Store } from '../helpers/configured-service.ts';
import { engineRecords } from '../../src/adapters/qwenwork-cn/engine.ts';
import { createPlugin } from '../../src/adapters/cline-cli/extension/index.ts';
import { normalizeTaskTrace } from '../../src/adapters/_shared/task-trace.ts';
import { filterUploadTraces } from '../../src/storage/upload-filter.ts';
import type { AgentEvent, TraceInput } from '../../src/adapters/types.ts';

const now = 1767000000000;
test('Qwen engine joins result status only to the matching response and keeps partial output and time', () => {
  const statuses = { callId: 'b', status: 'error', executionStatus: 'failed', errorType: 'ENOENT', resultDisplay: 'private UI' };
  const response = (id: string) => ({functionResponse:{id, response:{output:'partial '+id}}});
  const records = [
    {type:'user', provenance:'real_user', parts:[{text:'q'}]},
    {type:'assistant', parts:['a','b','c'].map(id=>({functionCall:{id,name:'run',args:{}}}))},
    {type:'tool_result', parts:[response('a'),response('b')], toolCallResult:statuses},
    {type:'tool_result', parts:[response('c')], toolCallResult:{callId:'c',status:'success',executionStatus:'completed'}},
  ].map(({parts,...data},i)=>({sourceId:String(i),raw:{...data,sessionId:'s',uuid:String(i),parentUuid:String(i-1),timestamp:now+i,message:{parts}}}));
  const event:AgentEvent={agentType:'qwenwork-cn',nativeSessionId:'s',nativeTurnId:'s########1',cwd:'/test',event:'turn-end',records};
  const out=filterUploadTraces(engineRecords(event,'0'),'qwenwork-cn').map(r=>r.message!);
  assert.deepEqual(out.map(m=>m.chat_time),[0,1,2,2,3].map(i=>new Date(now+i).toISOString()));
  assert.deepEqual(out.slice(2).map(m=>m.tool_call_id),['a','b','c']);
  assert.deepEqual(JSON.parse(String(out[2].content)),{output:'partial a'});
  assert.match(String(out[3].content),/partial b/);
  for(const item of ['error','failed','ENOENT'])assert.ok(String(out[3].content).includes(item));
  assert.doesNotMatch(JSON.stringify(out),/private UI/);
  assert.match(String(out[4].content),/success/);
  assert.doesNotMatch(String(out[4].content),/is_error|ENOENT|failed/);
});

test('Cline keeps client and provider execution on local message blocks only, including replay', async t => {
  const captured:TraceInput[]=[], started=Date.now()+10000;
  const plugin=createPlugin(async e=>{captured.push(...e.records??[]);return {sessionId:'local',conversationId:e.turnKey??null,overview:'',context:''};});
  plugin.setup({}, {cwd:'/fixture',session:{sessionId:'s'}});
  const messages:any[]=[{id:'u',role:'user',content:'q',createdAt:started}];
  const snapshot={agentId:'actor',runId:'run',messages};
  await plugin.hooks.beforeRun({snapshot});
  for(const execution of ['client','provider']) {
    for(const type of ['tool-call','tool-result']) {
      const part={type,execution,toolName:'run',toolCallId:execution+'-id',...(type==='tool-call'?{input:{}}:{output:'ok'})};
      const item={id:'m'+messages.length,role:type==='tool-call'?'assistant':'tool',content:[part],createdAt:started+messages.length};
      messages.push(item);await plugin.hooks.onEvent({snapshot,message:item});
    }
  }
  await plugin.hooks.afterRun({snapshot,result:{messages}});
  const store=new Store(':memory:');
  t.after(()=>store.close());
  store.bindProject('test','/fixture','space','https://fixture.invalid','cline-cli');
  const session=store.registerSession({agentType:'cline-cli',nativeSessionId:'s',cwd:'/fixture'});
  store.startTurn(session.id,'u');
  const data=captured.map(r=>normalizeTaskTrace('cline-cli',r)!);
  store.capture(session.id,data);
  const saved=store.rows('SELECT sourceId,message FROM traces ORDER BY rowid');
  assert.equal(saved.length,5);
  const local=saved.map(row=>({sourceId:String(row.sourceId),raw:{},message:JSON.parse(String(row.message))}));
  assert.deepEqual(local.slice(1).map(r=>(r.message!.content as any[])[0].execution),['client','client','provider','provider']);
  const wire=filterUploadTraces(local,'cline-cli').map(r=>r.message!);
  assert.equal(wire.length,5);
  assert.deepEqual(wire.map(m=>m.chat_time),messages.map(m=>new Date(m.createdAt).toISOString()));
  assert.doesNotMatch(JSON.stringify(wire),/"execution":/);
});
