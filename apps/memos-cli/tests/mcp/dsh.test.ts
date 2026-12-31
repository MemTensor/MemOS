import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { once } from 'node:events';
import { setTimeout as delay } from 'node:timers/promises';
import { mkdtemp, mkdir, rm, realpath } from 'node:fs/promises';
import { join } from 'node:path';
import { accountSpaces, PluginService } from '../helpers/configured-service.ts';
import { createLocalServer } from '../../src/server/http.ts';
import { apply as applyIdentity } from '../../src/adapters/deepseek-harness/extension/index.ts';
import { apply as applyMcp } from '../../src/adapters/deepseek-harness/mcp.ts';
import { StdioMcpClient } from '../../src/mcp/client.ts';

async function fixture(t: TestContext) {
 const home=await realpath(await mkdtemp('/tmp/memos-dsh-standard-'));t.after(()=>rm(home,{recursive:true,force:true}));
 const service=new PluginService(join(home,'data'),{home,codexRoots:[]});service.configure({apiKey:'fixture'});
 accountSpaces(service, 'A', 'B');
 t.after(()=>service.stop());
 const calls:any[]=[];
 const {call, callRaw}=service.cloud;
 service.cloud.call=async<T>()=>({content:'',topic_detail_list:[]} as T);
 service.cloud.callRaw=async<T>(_endpoint:string,body:any)=>{calls.push(body);return {project_detail_list:{topics:[{id:'topic',space_id:body.space_ids[0],content:'MARKER-'+body.space_ids[0]}]}} as T;};
 const local=createLocalServer(service);local.listen(0,'127.0.0.1');await once(local,'listening');t.after(()=>new Promise<void>(done=>local.close(()=>done())));
 const address=local.address();assert.ok(address&&typeof address!=='string');
 const env={HOME:home,MEMOS_PM_DATA_DIR:join(home,'data'),MEMOS_PM_URL:`http://127.0.0.1:${address.port}`,DSH_SESSION_ID:'deliberately-stale-process-hint'};
 const handlers=new Map<string,(...args:any[])=>any>(),tools=new Map<string,any>(),cleanups:Array<()=>Promise<void>|void>=[];let provider:any;
 const ctx={on(name:string,handler:(...args:any[])=>any){handlers.set(name,handler);return()=>handlers.delete(name);},
  bail(name:string,...args:any[]){return handlers.get(name)?.(...args);},effect(setup:()=>any){cleanups.push(setup());},
  systemPrompt:{context(value:any){provider=value;return()=>{};}},tools:{register(tool:any){tools.set(tool.name,tool);return()=>{tools.delete(tool.name);};}}};
 const send=Object.assign(async(event:any)=>({sessionId:'local-'+event.nativeSessionId,conversationId:event.turnKey??null,overview:'',context:''}),{activation:async()=>true,createContext:(identity:any)=>service.createContext(identity)});
 applyIdentity(ctx,{},send);
 t.after(async()=>{for(const cleanup of cleanups.reverse())await cleanup();});
 const entry=new URL('../../src/mcp/server.ts',import.meta.url).pathname;
 await applyMcp(ctx,{command:process.execPath,args:[entry,'--agent','deepseek-harness'],env});
 assert.equal([...tools.keys()].filter(name=>name.startsWith('mcp__')).length,8);assert.ok(tools.has('memos'));
 const roots=[join(home,'A'),join(home,'B')];for(const root of roots)await mkdir(root);
 for(const [i,root]of roots.entries())service.store.bindProject('project',root,i?'B':'A',service.config.value.baseUrl,'deepseek-harness');
 const admit=async(sid:string,cwd:string,turn:number,agent?:any)=>{
  agent??={session:{id:sid,header:{cwd}}};
  if(turn===1)await handlers.get('agent/created')!({agent});
  const toolSet={};provider.text({agent,toolSet});
  const messages=[{id:sid+'-user-'+turn,role:'user',source:{kind:'user'},content:[{type:'text',text:'same question'}]}];
  await handlers.get('agent/pre-step')!({agent,messages,turn,step:1},async()=>({kind:'enter',messages}));
  return {agent,toolSet,signal:new AbortController().signal,callId:'same-call-id'};
 };
 const search=tools.get('mcp__memos__search_project_memory');
 return {admit,roots,search,calls,service,ctx,entry,env,tools,call,callRaw};
}

test('DSH carries its admitted call identity over standard MCP and isolates sessions, Agents and stale steps',async t=>{
 const {admit,roots,search,calls,service,ctx,entry,env}=await fixture(t);
 const a1=await admit('A1',roots[0]!,1),a2=await admit('A2',roots[0]!,1),b1=await admit('B1',roots[1]!,1);
 const results=await Promise.all([a1,a2,b1].map(execution=>search.execute({query:'same query'},execution)));
 assert.deepEqual(results.map(result=>result.structuredContent.data.project_detail_list.topics[0].space_id),['A','A','B']);
 // Independent searches may reach the cloud out of order. The replies above must still match their callers.
 assert.deepEqual(calls.map(body=>body.space_ids).sort(),[['A'],['A'],['B']]);
 assert.doesNotMatch(JSON.stringify(results),/createContext|private|agentType|nativeSessionId/);
 const original=await ctx.bail('memos/mcp-context',a1);assert.ok(original);
 await admit('A1',roots[0]!,2,a1.agent);
 await assert.rejects(search.execute({query:'late'},a1),/valid host context/);
 await assert.rejects(search.execute({query:'foreign set'},{...a2,toolSet:b1.toolSet}),/valid host context/);
 const client=new StdioMcpClient({command:process.execPath,args:[entry,'--agent','deepseek-harness'],env:{...process.env,...env,DSH_SESSION_ID:undefined}});t.after(()=>client.close());
 const replay=await client.callTool('search_project_memory',{query:'replay'},{context:original});assert.equal(replay.isError,true);
 service.store.bindProject('project',roots[0]!,'C',service.config.value.baseUrl,'claude-code');
 const other=(await service.createContext({agentType:'claude-code',nativeSessionId:'A2',nativeTurnId:'A2-user-1',cwd:roots[0]!,event:'turn-start'})).createContext;
 const foreign=await client.callTool('search_project_memory',{query:'foreign Agent'},{context:other});assert.equal(foreign.isError,true);assert.equal(calls.length,3);
});

test('DSH runs up to 20 MCP searches and routes each reply to its own session and Space',async t=>{
 const {admit,roots,search,service,callRaw}=await fixture(t);
 // Hold a full group of searches open. A 21st request must wait for a free slot.
 const users=[];
 for(let k=0;k<21;k++)users.push(await admit('parallel-'+k,roots[k%2]!,1));
 let release!:()=>void, notifyFull!:()=>void;
 const gate=new Promise<void>(resolve=>{release=resolve;});
 const full=new Promise<void>(resolve=>{notifyFull=resolve;});
 let active=0, peak=0, started=0;
 service.cloud.callRaw=callRaw;
 t.mock.method(service.cloud.searches,'post',async (_url:unknown,_headers:unknown,raw:string)=>{
  const body=JSON.parse(raw!);
  const query=String(body.query);
  started++;
  peak=Math.max(peak,++active);
  if(active===20)notifyFull();
  try {
   await gate;
   return Response.json({code:0,data:{project_detail_list:{topics:[{id:query,space_id:body.space_ids[0]},{id:'foreign',space_id:'OTHER'}]}}});
  } finally { active--; }
 });
 const requests=users.map((execution,k)=>search.execute({query:'request-'+k},execution));
 try {
  await Promise.race([full,new Promise<void>((_,reject)=>setTimeout(()=>reject(Error('searches did not overlap')),4000).unref())]);
  await delay(25);
  assert.equal(started,20);
 } finally {release();}
 const replies=await Promise.all(requests);
 assert.equal(peak,20);
 for(const [k,result] of replies.entries()){
  assert.deepEqual(result.structuredContent.data.project_detail_list.topics,[{id:'request-'+k,space_id:k%2?'B':'A'}]);
 }
});

test('DSH MCP waits for earlier reads and finishes each write before starting the next operation',async t=>{
 const {admit,roots,search,service,tools}=await fixture(t);
 const actor=await admit('writer',roots[0]!,1);
 const write=tools.get('mcp__memos__add_conclusions');
 const order:string[]=[];
 service.cloud.callRaw=async<T>(_endpoint:string,body:any)=>{
  order.push(body.query);
  await delay(30);
  order.push(body.query+' done');
  return {project_detail_list:{topics:[]}} as T;
 };
 let writes=0;
 service.cloud.call=async<T>(endpoint:string)=>{
  assert.equal(endpoint,'add/message');
  const name='write '+ ++writes;
  order.push(name);
  await delay(30);
  order.push(name+' done');
  return {success:true,task_id:'task-'+writes} as T;
 };
 const results=await Promise.all([
  search.execute({query:'first'},actor),
  write.execute({conclusions:['one']},actor),
  write.execute({conclusions:['two']},actor),
  search.execute({query:'last'},actor)
 ]);
 assert.deepEqual(results.map(r=>r.structuredContent.status),['EMPTY','ACCEPTED','ACCEPTED','EMPTY']);
 assert.deepEqual(order,['first','first done','write 1','write 1 done','write 2','write 2 done','last','last done']);
});

test('DSH independent sessions can read past a write and write past a read', async t => {
 const {admit, roots, search, service, tools} = await fixture(t);
 const [reader,writer,other] = await Promise.all(['reader','writer','other'].map(id=>admit(id,roots[0]!,1)));
 let release!: () => void;
 const gate = new Promise<void>(resolve=>{release=resolve;});
 const calls:string[] = [];
 service.cloud.callRaw=async<T>(_endpoint:string,body:any)=>{
  calls.push(body.query);
  if(body.query==='held') await gate;
  return {project_detail_list:{topics:[]}} as T;
 };
 service.cloud.call=async<T>()=>{
  calls.push('write');
  await gate;
  return {success:true,task_id:'receipt'} as T;
 };
 const jobs=[search.execute({query:'held'},reader)];
 try {
  await t.waitFor(()=>assert.deepEqual(calls,['held']));
  jobs.push(tools.get('mcp__memos__add_conclusions').execute({conclusions:['one']},writer));
  await t.waitFor(()=>assert.deepEqual(calls,['held','write']));
  jobs.push(search.execute({query:'free'},other));
  await t.waitFor(()=>assert.deepEqual(calls,['held','write','free']));
 } finally {
  release();
  await Promise.all(jobs);
 }
});

test('a queued MCP submission cannot follow a Space into a new binding', async t => {
 const {admit, roots, service, tools, call} = await fixture(t);
 const actor = await admit('queued',roots[0]!,1);
 service.cloud.call = call;
 const post = t.mock.method(service.cloud.writes,'post',async () => Response.json({code:0,data:{success:true,task_id:'unexpected'}}));
 let release!: () => void;
 const gate = new Promise<void>(resolve=>{release=resolve;});
 const pool = service.cloud.writes;
 const held = Array.from({length:pool.limit},()=>pool.run(new AbortController().signal,()=>gate));
 const result = assert.rejects(tools.get('mcp__memos__add_conclusions').execute({conclusions:['queued']},actor),/NOT_BOUND|CONTEXT_MISSING|UNAVAILABLE/);
 try {
  await t.waitFor(()=>assert.equal(pool.backlogged,true));
  const scope = service.store.memory.resolve('deepseek-harness',roots[0]!)!;
  service.unbind(scope.id,'A');
  service.store.bind(scope.id,'A',service.config.value.baseUrl);
 } finally {
  release();
  await Promise.all(held);
 }
 await result;
 assert.equal(post.mock.callCount(),0);
});

test('DSH exposes attachments and forwards the selected picture as an image, not a placeholder', async t => {
 const {admit, roots, service, tools} = await fixture(t);
 const actor = await admit('image-writer', roots[0]!, 1);
 const write = tools.get('mcp__memos__add_materials');
 assert.equal(write.parameters.properties.messages.items.properties.attachments.items.type, 'string');
 assert.match(write.description, /attachments/);
 const url = 'https://example.invalid/diagram.png';
 const sent: any[] = [];
 service.cloud.call = async <T>(endpoint: string, body: unknown) => {
  assert.equal(endpoint, 'add/message');
  sent.push(body);
  return {success: true, task_id: 'image-task'} as T;
 };
 const result = await write.execute({messages: [{role: 'user', content: 'Use a blue gradient', attachments: [url]}]}, actor);
 assert.equal(result.structuredContent.status, 'ACCEPTED');
 assert.equal(sent.length, 1);
 assert.deepEqual(sent[0].space_ids, ['A']);
 assert.deepEqual(sent[0].allow_memory_view, ['project']);
 assert.deepEqual(sent[0].messages, [{role: 'user', content: [
  {type: 'text', text: 'Use a blue gradient'}, {type: 'image_url', image_url: {url}},
 ]}]);
 await assert.rejects(write.execute({messages: [{role: 'user', content: [{type: 'image_url', image_url: {url}}]}]}, actor));
 assert.equal(sent.length, 1);
});
