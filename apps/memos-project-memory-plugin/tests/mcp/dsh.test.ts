import test from 'node:test';
import assert from 'node:assert/strict';
import { once } from 'node:events';
import { mkdtemp, mkdir, rm, realpath } from 'node:fs/promises';
import { join } from 'node:path';
import { accountSpaces, PluginService } from '../helpers/configured-service.ts';
import { createLocalServer } from '../../src/server/http.ts';
import { apply as applyIdentity } from '../../src/adapters/deepseek-harness/extension/index.ts';
import { apply as applyMcp } from '../../src/adapters/deepseek-harness/mcp.ts';
import { StdioMcpClient } from '../../src/mcp/client.ts';

test('DSH carries its admitted call identity over standard MCP and isolates sessions, Agents and stale steps',async t=>{
 const home=await realpath(await mkdtemp('/tmp/memos-dsh-standard-'));t.after(()=>rm(home,{recursive:true,force:true}));
 const service=new PluginService(join(home,'data'),{home,codexRoots:[]});service.configure({apiKey:'fixture'});
 accountSpaces(service, 'A', 'B');
 t.after(()=>service.stop());
 const calls:any[]=[];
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
 const a1=await admit('A1',roots[0]!,1),a2=await admit('A2',roots[0]!,1),b1=await admit('B1',roots[1]!,1);
 const search=tools.get('mcp__memos__search_project_memory');
 const results=await Promise.all([a1,a2,b1].map(execution=>search.execute({query:'same query'},execution)));
 assert.deepEqual(results.map(result=>result.structuredContent.data.project_detail_list.topics[0].space_id),['A','A','B']);
 assert.deepEqual(calls.map(body=>body.space_ids),[['A'],['A'],['B']]);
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
