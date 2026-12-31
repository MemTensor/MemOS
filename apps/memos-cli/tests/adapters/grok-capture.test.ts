import test from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdtemp, mkdir, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { createLocalServer } from '../../src/server/http.ts';
import { PluginService } from '../helpers/configured-service.ts';
import type { Message } from '../../src/adapters/types.ts';

const user={role:'user',message:{content:[{type:'text',text:'<user_query>test</user_query>'}]}};
const call=(id:string)=>({type:'tool_use',id,name:'Read',input:{path:'file'}});
const assistant=(...content:unknown[])=>({role:'assistant',message:{content}});
const text={type:'text',text:'checking'};
const answer=assistant({type:'text',text:'finished'});

async function fixture(t:test.TestContext){
 const home=await mkdtemp(join(tmpdir(),'grok-capture-'));
 const dir=join(home,'agent-transcripts','native'),transcriptPath=join(dir,'native.jsonl');
 await mkdir(dir,{recursive:true});
 const service=new PluginService(join(home,'data'),{home,codexRoots:[]});
 const server=createLocalServer(service);
 t.after(async()=>{
  server.closeAllConnections();
  await new Promise<void>(resolve=>server.close(()=>resolve()));
  await service.stop();
  await rm(home,{recursive:true,force:true});
 });
 server.listen(0,'127.0.0.1');
 await once(server,'listening');
 const addr=server.address();
 assert.ok(addr&&typeof addr!=='string');
 const env={HOME:home,PATH:process.env.PATH,MEMOS_PM_DATA_DIR:join(home,'data'),MEMOS_PM_URL:'http://127.0.0.1:'+addr.port,GROK_SESSION_ID:'native'};
 const {store}=service;
 service.configure({apiKey:'fixture-only'});
 store.bindProject('project',home,'space',service.config.value.baseUrl,'grok-build');
 const write=(...rows:unknown[])=>writeFile(transcriptPath,rows.map(r=>JSON.stringify(r)).join('\n'));
 const send=async(hookEventName:string,extra:Record<string,unknown>={})=>{
  const input={hookEventName,sessionId:'native',cwd:home,transcriptPath,transcript_path:transcriptPath,timestamp:new Date().toISOString(),...extra};
  const child=spawn(process.execPath,[fileURLToPath(new URL('../../src/adapters/grok-build/index.ts',import.meta.url)),hookEventName],{env});
  let errors='';
  child.stderr.on('data',chunk=>{errors+=chunk;});
  child.stdin.end(JSON.stringify(input));
  assert.equal((await once(child,'close'))[0],0);
  assert.equal(errors,'');
  return input.timestamp;
 };
 const messages=()=>store.rows('SELECT message FROM traces ORDER BY id').map(r=>JSON.parse(String(r.message)) as Message);
 return {write,send,store,messages};
}

test('Grok saves only final calls with their results, including parallel calls and failures',async t=>{
 const {send,write,messages,store}=await fixture(t);
 const submitted=await send('UserPromptSubmit',{prompt:'test',promptId:'turn'});
 const tool={toolUseId:'a',toolName:'read_file',toolResult:'result'};
 await write(user,assistant(call('a')));
 await send('PreToolUse',tool);
 const finished=await send('PostToolUse',tool);
 await write(user,assistant(text,call('a')),assistant(call('b'),call('c')));
 await send('PostToolUseFailure',{toolUseId:'c',errorMessage:'failed'});
 await send('PostToolUse',{...tool,toolUseId:'b'});
 assert.deepEqual(messages().map(m=>m.role),['user']);
 await write(user,assistant(text,call('a')),assistant(call('b'),call('c')),answer);
 await send('Stop',{promptId:'turn'});
 await send('Stop',{promptId:'turn'});
 const rows=messages();
 const blocks=rows.flatMap(m=>Array.isArray(m.content)?m.content as any[]:[]);
 assert.deepEqual(blocks.filter(b=>b.type==='tool_use').map(b=>b.id),['a','b','c']);
 assert.equal(blocks.filter(b=>b.text===text.text).length,1);
 assert.equal(rows.find(m=>m.tool_call_id==='c')?.isError,true);
 assert.equal(store.batches().length,1);
 const batch=store.batches()[0]!.messages;
 assert.deepEqual(batch.flatMap(m=>m.tool_calls??[]).map((c:any)=>c.id),['a','b','c']);
 assert.equal(batch.filter(m=>m.content==='checking').length,1);
 for(const group of [rows,batch]){
  assert.deepEqual(group.filter(m=>m.role!=='user').map(m=>m.role),['assistant','tool','assistant','tool','tool','assistant']);
  assert.equal(group[0]?.chat_time,submitted);
  assert.equal(group.find(m=>m.tool_call_id==='a')?.chat_time,finished);
  assert.ok(group.filter(m=>m.role==='assistant').every(m=>m.chat_time===undefined));
 }
});

test('Grok recovers a missing Stop before the next prompt and preserves hook-only results',async t=>{
 const {send,write,store}=await fixture(t);
 await send('UserPromptSubmit',{prompt:'first',promptId:'one'});
 await write(user,assistant(call('a')));
 await send('PostToolUse',{toolUseId:'a',toolResult:'first result'});
 await send('PostToolUseFailure',{toolUseId:'missing',errorMessage:'interrupted'});
 await write(user,assistant(text,call('a')),answer);
 await send('UserPromptSubmit',{prompt:'second',promptId:'two'});
 await write(user,assistant(text,call('a')),answer,user,assistant(call('b')),answer);
 await send('PostToolUse',{toolUseId:'b',toolResult:'second result'});
 await send('SessionEnd',{transcriptPath:undefined,transcript_path:undefined});
 const batches=store.batches();
 assert.equal(batches.length,2);
 assert.deepEqual(batches.map(b=>b.messages.filter(m=>m.role==='tool').map(m=>m.tool_call_id)),[['a','missing'],['b']]);
 assert.deepEqual(batches.map(b=>b.messages.flatMap(m=>m.tool_calls??[]).map((c:any)=>c.id)),[['a'],['b']]);
});

test('Grok ignores intermediate compaction and child snapshots and leaves legacy ACP unchanged',async t=>{
 const {send,write,messages,store}=await fixture(t);
 await send('UserPromptSubmit',{prompt:'test',promptId:'one'});
 await write(user,assistant(call('a')));
 await send('PreCompact');
 await send('SubagentStop');
 await send('PostToolUse',{toolUseId:'a',toolResult:'ok'});
 await write(user,assistant(text,call('a')),answer);
 await send('Stop',{promptId:'one'});
 const ids=store.batches()[0]!.messages.flatMap(m=>m.tool_calls??[]).map((c:any)=>c.id);
 assert.deepEqual(ids,['a']);
 await send('UserPromptSubmit',{prompt:'legacy',promptId:'two',transcriptPath:undefined,transcript_path:undefined});
 await send('PostToolUse',{toolUseId:'legacy',toolResult:'ok',transcriptPath:'/fixtures/native/updates.jsonl',transcript_path:undefined});
 assert.equal(messages().at(-1)?.tool_call_id,'legacy');
});
