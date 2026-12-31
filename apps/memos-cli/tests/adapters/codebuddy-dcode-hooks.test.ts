import assert from 'node:assert/strict';
import test from 'node:test';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { captureTurn } from '../../src/storage/turn-capture.ts';
import { normalizeHook } from '../../src/adapters/_shared/hooks.ts';
import { filterUploadTraces } from '../../src/storage/upload-filter.ts';
import { Store } from '../helpers/configured-service.ts';

const failure={hook_event_name:'PostToolUseFailure',session_id:'main',prompt_id:'turn',cwd:'/fixture',
  tool_name:'read',tool_input:{path:'file'},tool_use_id:'a',error:'denied'};
for(const agent of ['deepagents-dcode','codebuddy-cli']) test(agent+' keeps failed tool identity across hook, transcript and retries',async t=>{
  const store=new Store(':memory:');
  const dir=await mkdtemp(join(tmpdir(),'failed-tools-'));
  t.after(async()=>{store.close();await rm(dir,{recursive:true,force:true});});
  store.bindProject('P',dir,'space','https://fixture.invalid',agent);
  const session=store.registerSession({agentType:agent,nativeSessionId:'main',cwd:dir});
  store.startTurn(session.id,'turn');
  const timestamp=Date.now()+1000;
  const hook={...failure,cwd:dir,timestamp};
  const capture=async(data:Record<string,unknown>)=>{
    const e=await normalizeHook(agent,{...data,cwd:dir});
    store.capture(session.id,e.records??[]);
    return filterUploadTraces(e.records??[],agent).map(r=>r.message!);
  };
  const first=await capture(hook);
  assert.equal(first.length,2);
  assert.equal((first[0].tool_calls?.[0] as any)?.id,'a');
  assert.equal(first[0].chat_time,undefined);
  assert.equal(first[1].tool_call_id,'a');
  assert.match(String(first[1].content),/is_error.*denied/);
  await capture(hook);
  const transcript_path=join(dir,'session.jsonl');
  const rows=agent==='deepagents-dcode'
    ? [{schema_version:1,thread_id:'main',agent_id:null,role:'tool',name:'read',record_id:'message-1',message_id:'message-1',content:'denied',sequence:0}]
    : [{role:'assistant',content:[{type:'tool_use',id:'a',name:'read',input:{path:'file'}}]},
       {role:'user',content:[{type:'tool_result',tool_use_id:'a',content:'denied',is_error:true}]}];
  await writeFile(transcript_path,rows.map(row=>JSON.stringify({...row,timestamp})).join('\n')+'\n');
  await capture({...hook,transcript_path});
  await capture({hook_event_name:'Stop',session_id:'main',prompt_id:'turn',transcript_path});
  assert.equal(store.rows('SELECT message FROM traces').length,2);
  const second=await capture({...hook,tool_use_id:'b',error:'second'});
  assert.equal(second.at(-1)?.tool_call_id,'b');
  assert.equal(store.rows('SELECT message FROM traces').length,4);
});

test('DCode ties subagent start and stop to the explicit ID and reads only its own transcript',async t=>{
  const dir=await mkdtemp(join(tmpdir(),'dcode-child-'));
  t.after(()=>rm(dir,{recursive:true,force:true}));
  const transcript_path=join(dir,'root.jsonl'),agent_transcript_path=join(dir,'child.jsonl');
  const row={schema_version:1,thread_id:'main',sequence:0,role:'assistant',record_id:'m',content:'answer'};
  await writeFile(transcript_path,JSON.stringify({...row,content:'parent'})+'\n');
  const base={session_id:'main',agent_id:'a1',agent_type:'explore',cwd:dir,transcript_path,prompt_id:'turn'};
  const store=new Store(':memory:');
  t.after(()=>store.close());
  store.bindProject('P',dir,'space','https://fixture.invalid','deepagents-dcode');
  const root=await normalizeHook('deepagents-dcode',{session_id:'main',prompt_id:'turn',cwd:dir,hook_event_name:'UserPromptSubmit',prompt:'question'});
  captureTurn(store,root,true);
  const start=await normalizeHook('deepagents-dcode',{...base,hook_event_name:'SubagentStart'});
  assert.equal(start.nativeSessionId,'a1');assert.equal(start.parentNativeSessionId,'main');
  assert.deepEqual(start.records,[]);
  captureTurn(store,start,true);
  const stop={...base,agent_transcript_path,hook_event_name:'SubagentStop',last_assistant_message:'answer'};
  await writeFile(agent_transcript_path,JSON.stringify({...row,agent_id:'a1'})+'\n');
  const child=await normalizeHook('deepagents-dcode',stop);
  assert.equal(child.nativeSessionId,'a1');assert.equal(child.parentNativeSessionId,'main');
  assert.equal(child.event,'session-end');
  assert.deepEqual(child.records!.map(r=>r.message?.content),['answer']);
  captureTurn(store,child,true);
  captureTurn(store,child,true);
  const saved=store.rows('SELECT s.nativeSessionId,s.parentNativeSessionId,t.message,u.completedAt FROM traces t JOIN sessions s ON s.id=t.sessionId JOIN turns u ON u.id=t.conversationId ORDER BY t.id');
  assert.deepEqual(saved.map(r=>[r.nativeSessionId,r.parentNativeSessionId,JSON.parse(String(r.message)).content,!!r.completedAt]),
    [['main',null,'question',false],['a1','main','answer',true]]);
  assert.equal(JSON.parse(String(saved[1].message)).chat_time,undefined);
  await writeFile(agent_transcript_path,JSON.stringify({...row,agent_id:'a2',content:'different'})+'\n');
  const mismatch=await normalizeHook('deepagents-dcode',stop);
  assert.deepEqual(mismatch.records,[]);
  const absent=await normalizeHook('deepagents-dcode',{...stop,agent_id:undefined});
  assert.equal(absent.event,'trace-available');assert.deepEqual(absent.records,[]);
});

test('CodeBuddy native JSONL keeps callId, native time and failure output when the file arrives before the callback',async t=>{
  const dir=await mkdtemp(join(tmpdir(),'codebuddy-native-'));
  t.after(()=>rm(dir,{recursive:true,force:true}));
  const transcript_path=join(dir,'session.jsonl'),timestamp=Date.now();
  const rows=[
    {type:'function_call',id:'item-1',callId:'a',name:'read',arguments:'{"path":"file"}',timestamp},
    {type:'function_call_result',id:'item-2',callId:'a',name:'read',status:'incomplete',output:{type:'text',text:'partial'},timestamp:timestamp+1},
  ];
  await writeFile(transcript_path,rows.map(row=>JSON.stringify(row)).join('\n')+'\n');
  const capture=async(data:Record<string,unknown>)=>{
    const e=await normalizeHook('codebuddy-cli',{...data,session_id:'main',cwd:dir,transcript_path});
    return filterUploadTraces(e.records??[],'codebuddy-cli').map(r=>r.message!);
  };
  const file=await capture({hook_event_name:'Stop'});
  assert.equal(file.length,2);
  assert.equal((file[0].tool_calls?.[0] as any).id,'a');
  assert.equal(file[0].chat_time,new Date(timestamp).toISOString());
  assert.equal(file[1].tool_call_id,'a');
  assert.equal(file[1].chat_time,new Date(timestamp+1).toISOString());
  assert.match(String(file[1].content),/is_error.*partial/);
  const merged=await capture({...failure,call_id:'a',tool_use_id:undefined});
  assert.equal(merged.length,2);
  assert.match(String(merged[1].content),/partial/);
  assert.match(String(merged[1].content),/denied/);
});
