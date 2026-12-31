import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { normalizeHook } from '../../src/adapters/_shared/hooks.ts';
import { normalizeTaskTrace } from '../../src/adapters/_shared/task-trace.ts';
import { qwenworkRecords } from '../../src/adapters/qwenwork-cn/capture.ts';
import { Store } from '../helpers/configured-service.ts';

const timestamp='2026-12-30T10:00:00.001Z';
const submitted={type:'user',provenance:'real_user',uuid:'u',sessionId:'s',timestamp,
 systemPayload:{displayText:'question',hookContext:'injected'},
 message:{role:'user',parts:[{text:'question'},{text:'<qwen:user-prompt-submit-context>injected</qwen:user-prompt-submit-context>'}]}};
const answer={type:'assistant',provenance:'assistant_output',uuid:'a',parentUuid:'response',sessionId:'s',timestamp,
 message:{role:'model',parts:[{text:'answer'}]}};

async function stop(agent:string, rows:unknown[]) {
 const dir=await mkdtemp(join(tmpdir(),'native-context-'));
 try {
  const path=join(dir,'s.jsonl');
  await writeFile(path,rows.map(r=>JSON.stringify(r)).join('\n')+'\n');
  return await normalizeHook(agent,{hook_event_name:'Stop',session_id:'s',cwd:dir,prompt_id:'s########0',transcript_path:path});
 } finally { await rm(dir,{recursive:true,force:true}); }
}

test('QwenWork binds a text-only response to one observed prompt through its telemetry parent chain',async t=>{
 const store=new Store(':memory:'); t.after(()=>store.close());
 const attribution={type:'system',subtype:'attribution_snapshot',uuid:'state',parentUuid:'u',sessionId:'s'};
 const response={type:'system',subtype:'ui_telemetry',uuid:'response',parentUuid:'state',sessionId:'s',
  systemPayload:{uiEvent:{'event.name':'qwen-code.api_response',prompt_id:'s########0',status_code:200}}};
 const records=[submitted,attribution,response,answer];
 const event=await stop('qwenwork-cn',records);
 assert.deepEqual(qwenworkRecords(store,event),[]);
 store.bindProject('p',store.home!,'space','https://fixture.invalid',event.agentType);
 const session=store.registerSession({...event,cwd:store.home!});
 store.startTurn(session.id,event.nativeTurnId!);
 const child={...response,uuid:'child',parentUuid:'a',systemPayload:{uiEvent:{...response.systemPayload.uiEvent,subagent_id:'child'}}};
 const read=async(rows:unknown[])=>qwenworkRecords(store,await stop('qwenwork-cn',rows)).map(r=>normalizeTaskTrace('qwenwork-cn',r)?.message);
 assert.deepEqual((await read([...records,child])).map(m=>[m?.role,m?.content,m?.chat_time]),
   [['user','question',timestamp],['assistant','answer',timestamp]]);
 assert.deepEqual(await read([submitted,attribution,{...child,parentUuid:'state'},answer]),[]);
 assert.deepEqual(await read([submitted,attribution,{...response,systemPayload:{uiEvent:{...response.systemPayload.uiEvent,prompt_id:'s########1'}}},answer]),[]);
 assert.deepEqual(await read([...records,{...submitted,uuid:'other'},{...response,uuid:'duplicate',parentUuid:'other'}]),[]);
});

test('Qwen Code uses submitted display text and excludes system permission snapshots before turn attribution',async()=>{
 const injected={type:'system',subtype:'permission_context_snapshot',provenance:'system',uuid:'p',sessionId:'s',
  message:{role:'user',parts:[{text:'permissions',partMetadata:{'qwen-code:permission-context':'auto'}}]}};
 const event=await stop('qwen-code',[submitted,injected,answer]);
 const messages=event.records!.flatMap(r=>normalizeTaskTrace(event.agentType,r)?.message??[]);
 assert.deepEqual(messages.map(m=>[m.role,m.content,m.chat_time]),[['user','question',timestamp],['assistant','answer',timestamp]]);
 const literal={...submitted,systemPayload:{},message:{role:'user',parts:[{text:'<system-reminder>permissions</system-reminder>'}]}};
 assert.equal((await stop('qwen-code',[literal,answer])).records![0]?.message?.content,literal.message.parts[0]!.text);
});

test('Droid excludes internal prompts before splitting turns and preserves user-visible text and tool results',async()=>{
 const message=(id:string,fields:object)=>({type:'message',id,timestamp,message:{role:'user',content:[{type:'text',text:id}],...fields}});
 const event=await stop('factory-droid',[message('notice',{visibility:'user_only',systemNotice:true}),
  message('internal',{visibility:'llm_only'}),message('submitted',{visibility:'user_only'}),
  message('result',{visibility:'llm_only',content:[{type:'tool_result',tool_use_id:'c',content:'ok'}]}),message('answer',{role:'assistant'})]);
 const rows=event.records!.flatMap(r=>normalizeTaskTrace(event.agentType,r)??[]);
 assert.deepEqual(rows.map(r=>[r.message?.role,r.message?.id,r.nativeTurnId]),
  [['user','submitted','s########0'],['tool','result','s########0'],['assistant','answer','s########0']]);
});
