import test from 'node:test';
import assert from 'node:assert/strict';
import { appendFile, mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { PluginService, accountSpaces } from '../helpers/configured-service.ts';
import { captureUploads } from '../helpers/capture-uploads.ts';
import { stageCapture } from '../../src/adapters/_shared/capture-inbox.ts';
import { processHook, hookEvents, normalizeHook } from '../../src/adapters/_shared/hooks.ts';
import { hasHostIdentity } from '../../src/cli/personal.ts';
import { kimiShellCommand, kimiMcpRequest } from '../../src/adapters/kimi-code/tools.ts';
import { handleMcp } from '../../src/mcp/server.ts';
import { executeMcpTool } from '../../src/mcp/service.ts';

const agentType = 'kimi-code';
const owner = '101:local-test';
const cli = ['space','list','--scope','project'];
const bash = {name:'Bash', args:{command:'memos space list --scope project'}};
const topics = {name:'mcp__memos__list_topics', args:{size:1}};

test('Kimi rejects missing identity before execution without directing CLI or MCP retries', async () => {
  const cliError = await kimiShellCommand(cli, {KIMI_CODE_SESSION_ID:''});
  assert.equal(cliError?.status,'CONTEXT_MISSING');
  assert.equal(cliError?.error?.message,'Missing execution context. Use a standalone `memos` command.');
  const input = {jsonrpc:'2.0',id:1,method:'tools/call',params:{name:'list_topics',_meta:{untrusted:true}}};
  const adapted = kimiMcpRequest(input)!;
  const reply = await handleMcp(input,{...adapted,run:async()=>assert.fail('must not execute')});
  assert.equal(reply?.result.structuredContent.status,'CONTEXT_MISSING');
  assert.equal(reply?.result.content[0].text,'This execution lacks valid host context.');
  assert.equal(reply?.result.structuredContent.error.message,reply?.result.content[0].text);
  const other = await handleMcp(input,{context:async()=>'',run:async()=>assert.fail('must not execute')});
  assert.equal(other?.result.content[0].text,reply?.result.content[0].text);
});

test('Kimi supplies a session-only shell marker and requires a synchronous invocation hook', () => {
  assert.equal(hasHostIdentity({KIMI_CODE_SESSION_ID:'s'}),true);
  assert.ok(hookEvents[agentType]!.includes('PreToolUse'));
});

async function fixture(t: test.TestContext) {
  const home = await mkdtemp(join(tmpdir(),'kimi-calls-'));
  const service = new PluginService(join(home,'data'),{home,codexRoots:[]});
  t.after(async()=>{ await service.stop(); await rm(home,{recursive:true,force:true}); });
  service.configure({apiKey:'test'});
  accountSpaces(service,'A','B');
  service.cloud.call = async <T>(endpoint:string, body:any) =>
    (endpoint==='search/memory' ? {content:'RECALL'} : {total:1,topic_detail_list:[{id:'topic',space_id:body.space_id}]}) as T;
  service.cloud.callRaw = async <T>()=>({project_detail_list:{}}) as T;
  const calls=service.kimiCalls;
  async function session(space:string) {
    const cwd=join(home,space), id='session-'+space, dir=join(home,'.kimi-code/sessions/work',id);
    const file=join(dir,'agents/main/wire.jsonl');
    await mkdir(join(dir,'agents/main'),{recursive:true});
    await mkdir(cwd);
    await appendFile(join(home,'.kimi-code/session_index.jsonl'),JSON.stringify({sessionId:id,workDir:cwd,sessionDir:dir})+'\n');
    await writeFile(file,'');
    service.store.bindProject(space,cwd,space,service.config.value.baseUrl,agentType);
    const append=(row:object)=>appendFile(file,JSON.stringify({agentId:'main',time:Date.now(),...row})+'\n');
    const request=Object.assign(service.event.bind(service),{createContext:service.createContext.bind(service)});
    const hook=(name:string,extra={})=>processHook(agentType,{session_id:id,cwd,hook_event_name:name,...extra},{request,env:{HOME:home}});
    const submit=async(n:number)=>{
      const prompt=[{type:'text',text:'question '+n}];
      const out=await hook('UserPromptSubmit',{prompt});
      assert.match(String(out),/RECALL/);
      const origin={kind:'user'},promptId='p'+n;
      await append({type:'turn.prompt',turnId:n,origin,promptId,input:prompt});
      await append({type:'context.append_message',message:{role:'user',id:promptId,origin,content:prompt}});
    };
    const invoke=async(callId:string,tool:typeof topics|typeof bash=topics,host=owner)=>{
      const result=await calls.register({owner:host,sessionId:id,cwd,callId,...tool});
      assert.equal(result.registered,true);
      await append({type:'context.append_loop_event',event:{type:'tool.call',turnId:'0',uuid:'uuid-'+callId,toolCallId:callId,...tool}});
    };
    await submit(0);
    return {id,cwd,append,hook,submit,invoke};
  }
  return {service,session,calls,home};
}

test('Kimi verifies CLI and MCP arguments against one live wire call and the same project turn',async t=>{
  const {calls,session,service}=await fixture(t);
  const a=await session('A');
  await a.invoke('cli',bash);
  const cmd={owner,sessionId:a.id,args:cli};
  assert.equal((await calls.redeem({...cmd,sessionId:'other'})).context,'');
  assert.equal((await calls.redeem({...cmd,args:['search','x']})).context,'');
  const identity=await service.projectContext((await calls.redeem(cmd)).context);
  assert.equal(identity?.nativeTurnId,'0');
  assert.equal(identity?.cwd,a.cwd);
  assert.equal((await calls.redeem(cmd)).context,'');
  await a.invoke('mcp');
  const mcp={owner,name:'list_topics',args:{size:1}};
  assert.equal((await calls.redeem({...mcp,owner:'other'})).context,'');
  assert.equal((await calls.redeem({...mcp,args:{size:2}})).context,'');
  const reply=await handleMcp({jsonrpc:'2.0',id:1,method:'tools/call',params:{name:mcp.name,arguments:mcp.args}},{
    context:async()=>(await calls.redeem(mcp)).context,
    run:(name,args,context)=>executeMcpTool(service,{name,arguments:args,context})
  });
  assert.equal(reply?.result.structuredContent.data.topic_detail_list[0].space_id,'A');
  assert.equal((await calls.redeem(mcp)).context,'');
  await a.append({type:'context.append_loop_event',event:{type:'content.part',turnId:'0',part:{type:'text',text:'answer'}}});
  await a.append({type:'turn.ended',turnId:0,reason:'completed'});
  await a.hook('Stop',{turn_id:0});
  await a.submit(1);
  assert.equal(await service.projectContext(identity!.token),undefined);
  const turns=service.store.rows('SELECT * FROM turns ORDER BY rowid');
  assert.equal(turns.length,2);
  assert.ok(turns[0]!.completedAt);
  assert.equal(turns[1]!.completedAt,null);
});

test('Kimi rejects ambiguous identical MCP calls, ended calls and missing wire evidence',async t=>{
  const {calls,session}=await fixture(t);
  const a=await session('A'),b=await session('B');
  const compound={name:'Bash',args:{command:'which memos; memos list --format json 2>&1 | head -c 2000'}};
  assert.equal((await calls.register({owner,sessionId:a.id,cwd:a.cwd,callId:'compound',...compound})).registered,false);
  assert.equal((await calls.redeem({owner,sessionId:a.id,args:['list','--format','json']})).context,'');
  const mcp={owner,name:'list_topics',args:{size:1}};
  await a.invoke('first');
  await b.invoke('second');
  assert.equal((await calls.redeem(mcp)).context,'');
  assert.equal((await calls.redeem(mcp)).context,'');
  await a.invoke('done',bash);
  await a.append({type:'context.append_loop_event',event:{type:'tool.result',toolCallId:'done',parentUuid:'uuid-done',result:{output:'ok'}}});
  assert.equal((await calls.redeem({owner,sessionId:a.id,args:cli})).context,'');
  await calls.register({owner,sessionId:a.id,cwd:a.cwd,callId:'missing',...topics});
  assert.equal((await calls.redeem(mcp)).context,'');
});

test('Kimi recovers a completed wire turn if the CLI exits before Stop is delivered',async t=>{
  const {session,service}=await fixture(t);
  const a=await session('A');
  await a.append({type:'context.append_loop_event',event:{type:'content.part',turnId:'0',part:{type:'text',text:'done'}}});
  await service.history.recoverNative(true);
  assert.equal(service.store.row('SELECT completedAt FROM turns')?.completedAt,null);
  await a.append({type:'turn.ended',turnId:0,reason:'completed'});
  await service.history.recoverNative(true);
  const turns=service.store.rows('SELECT * FROM turns');
  assert.equal(turns.length,1);
  assert.ok(turns[0]!.completedAt);
  assert.equal(service.store.rows('SELECT id FROM traces').length,2);
  await a.hook('Stop',{turn_id:0});
  assert.equal(service.store.rows('SELECT id FROM traces').length,2);
});

for (const staged of [false,true]) test('Kimi polling recovers a short reply before the regular scan with '+(staged?'only a staged Stop':'no Stop'),async t=>{
  const {service,session,home}=await fixture(t);
  t.mock.timers.enable({apis:['Date'],now:Date.now()});
  service.start();
  await service.sync(); // Finish startup recovery before the user submits.
  const a=await session('A');
  const question=new Date().toISOString();
  t.mock.timers.tick(250);
  const answer=new Date().toISOString();
  await a.append({type:'context.append_loop_event',event:{type:'content.part',turnId:'0',part:{type:'text',text:'done'}}});
  await a.append({type:'turn.ended',turnId:0,reason:'completed'});
  if(staged){
    const stop=await normalizeHook(agentType,{cwd:a.cwd,session_id:a.id,turn_id:0,hook_event_name:'Stop'},{event:'Stop',env:{HOME:home}});
    assert.ok(await stageCapture(stop,join(home,'data'),home));
  }
  const {uploads,call}=captureUploads();
  service.cloud.call=call;
  const clocks=()=>service.store.rows("SELECT json_extract(message,'$.chat_time') AS time FROM traces ORDER BY id").map(r=>r.time);
  await service.sync();
  assert.deepEqual(clocks(),[]);
  t.mock.timers.tick(5_000);
  await service.sync();
  assert.deepEqual(clocks(),[question,answer]);
  assert.equal(uploads.length,1);
  if(!staged) await a.hook('Stop',{turn_id:0});
  t.mock.timers.tick(35_000);
  await service.sync();
  assert.deepEqual(clocks(),[question,answer]);
  assert.equal(uploads.length,1);
});

test('Kimi short check only restores registered turns and leaves the regular scan due for the same wire',async t=>{
  const {service,session}=await fixture(t);
  t.mock.timers.enable({apis:['Date'],now:Date.now()});
  service.start();
  await service.sync();
  const a=await session('A');
  const finish=async (id:number)=>{
    await a.append({type:'context.append_loop_event',event:{type:'content.part',turnId:String(id),part:{type:'text',text:'answer '+id}}});
    await a.append({type:'turn.ended',turnId:id,reason:'completed'});
  };
  await finish(0);
  // Another completed wire turn exists but its submit has not reached the plugin.
  const origin={kind:'user'};
  await a.append({type:'turn.prompt',turnId:1,origin,promptId:'p1'});
  await a.append({type:'context.append_message',message:{role:'user',id:'p1',origin,content:'question 1'}});
  await finish(1);
  t.mock.timers.tick(5_000);
  await service.sync();
  const completed=()=>service.store.rows('SELECT id FROM turns WHERE completedAt IS NOT NULL').length;
  assert.equal(completed(),1);
  // Register the gap without scheduling a second short check. Only regular recovery can fill it.
  service.store.startTurn(String(service.store.row('SELECT id FROM sessions')!.id),'1',false);
  t.mock.timers.tick(55_000);
  await service.sync();
  assert.equal(completed(),2);
});

test('Kimi short check keeps a live turn open and does not rescan after a normal Stop',async t=>{
  const {service,session}=await fixture(t);
  t.mock.timers.enable({apis:['Date'],now:Date.now()});
  service.start();
  await service.sync();
  const a=await session('A');
  await a.append({type:'context.append_loop_event',event:{type:'content.part',turnId:'0',part:{type:'text',text:'answer'}}});
  t.mock.timers.tick(5_000);
  await service.sync();
  assert.equal(service.store.row('SELECT completedAt FROM turns')!.completedAt,null);
  assert.equal(service.store.rows('SELECT id FROM traces').length,0);
  await a.append({type:'turn.ended',turnId:0,reason:'completed'});
  await a.hook('Stop',{turn_id:0});
  await a.submit(1);
  await a.append({type:'context.append_loop_event',event:{type:'content.part',turnId:'1',part:{type:'text',text:'second'}}});
  await a.append({type:'turn.ended',turnId:1,reason:'completed'});
  await a.hook('Stop',{turn_id:1});
  const scans=t.mock.method(service.history,'recoverNative');
  t.mock.timers.tick(5_000);
  await service.sync();
  assert.equal(scans.mock.callCount(),0);
  assert.equal(service.store.rows('SELECT id FROM traces').length,4);
});
