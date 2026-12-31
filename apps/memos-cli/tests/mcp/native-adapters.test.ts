import test from 'node:test';
import assert from 'node:assert/strict';
import { createNativeMcp } from '../../src/adapters/_shared/native-mcp.ts';
import { mcpTools } from '../../src/mcp/tools.ts';
import { createHooks } from '../../src/adapters/opencode-v1/extension/index.ts';
import { createPlugin } from '../../src/adapters/opencode-v2/extension/index.ts';
import piExtension from '../../src/adapters/pi/extension/index.ts';
import { copilotMcpHooks } from '../../src/adapters/copilot-cli/extension/index.ts';
import type { Send } from '../../src/adapters/opencode-v1/extension/bridge.ts';
function fixture(agent:string) {
 const calls:any[]=[];
 const client={async listTools(){return mcpTools;},async callTool(name:string,args:unknown,meta:unknown){calls.push({name,args,meta});return {content:[{type:'text',text:'memory'}],structuredContent:{ok:true,data:{content:'memory'}}};},async close(){}};
 const mcp=createNativeMcp(agent,client);
 const send=Object.assign(async(e:any)=>({sessionId:e.nativeSessionId,conversationId:e.turnKey,context:'',overview:''}),{activation:async()=>true,createContext:async(e:any)=>({createContext:'cli-only',mcpContext:e.event==='turn-start'?`token:${e.nativeSessionId}:${e.turnKey??e.nativeTurnId}`:''})}) as Send;
 return {calls,mcp,send};
}
test('shared MCP bridge freezes private identity, validates business arguments and never sends missing context',async()=>{
 const f=fixture('pi');
 await assert.rejects(f.mcp.call('search_project_memory',{query:'q'},''),/context/);
 await assert.rejects(f.mcp.call('search_project_memory',{query:'q',context:'forged'},'token'),/business/);
 const result=await f.mcp.call('search_project_memory',{query:'q'},'fixed');
 assert.deepEqual(f.calls,[{name:'search_project_memory',args:{query:'q'},meta:{agentType:'pi',context:'fixed'}}]);
 assert.doesNotMatch(JSON.stringify(result),/fixed|agentType/);
 await f.mcp.close();await assert.rejects(f.mcp.call('search_project_memory',{query:'q'},'fixed'),/closed/);
});
test('OpenCode v1 native MCP uses exact assistant parent, isolates sessions and does not borrow another turn',async()=>{
 const f=fixture('opencode-v1');const history=new Map<string,any[]>();
 const hooks=await createHooks({directory:'/fixture',client:{session:{async messages(input:any){return{data:history.get(input.path.id)??[]};}}}},f.send,'opencode-v1',{mcp:f.mcp});
 for(const sid of ['A','B']){
  await hooks['chat.message']({sessionID:sid},{message:{id:'u1',role:'user'},parts:[]});
  history.set(sid,[{info:{id:'u1',role:'user'},parts:[]},{info:{id:'a1',role:'assistant',parentID:'u1'},parts:[{type:'tool',callID:'c1'}]}]);
  await hooks['tool.execute.before']({sessionID:sid,callID:'c1',tool:'memos_search_project_memory'},{args:{query:'q'}});
  await hooks.tool.memos_search_project_memory.execute({query:'q'},{sessionID:sid,messageID:'a1',callID:'c1'});
 }
 assert.deepEqual(f.calls.map(c=>c.meta.context),['token:A:u1','token:B:u1']);
 await assert.rejects(hooks.tool.memos_search_project_memory.execute({query:'q'},{sessionID:'A',messageID:'foreign',callID:'c1'}),/context/);
 await hooks.dispose();
});
test('pi native MCP reuses exact per-tool snapshot and clears it at completion',async()=>{
 const f=fixture('pi'),handlers=new Map<string,any>(),tools=new Map<string,any>(),entries:any[]=[];
 await piExtension({on(n,fn){handlers.set(n,fn);},registerTool(tool:any){tools.set(tool.name,tool);}},f.send,()=>({name:'bash',execute:async()=>({})}),f.mcp);
 const ctx={cwd:'/fixture',sessionManager:{getSessionId:()=> 's',getEntries:()=>entries,getBranch:()=>entries}};
 await handlers.get('input')({source:'interactive',text:'q'},ctx);await handlers.get('before_agent_start')({},ctx);
 entries.push({id:'user',type:'message',message:{role:'user',content:'q'}},{id:'assistant',type:'message',message:{role:'assistant',content:[{type:'toolCall',id:'c',name:'memos_search_project_memory'}]}});
 await handlers.get('tool_call')({toolCallId:'c',toolName:'memos_search_project_memory'},ctx);
 const result=await tools.get('memos_search_project_memory').execute('c',{query:'q'},undefined,undefined,ctx);
 assert.equal(f.calls.length,1);assert.match(f.calls[0].meta.context,/^token:s:/);assert.equal(result.content[0].text,'memory');
 await handlers.get('agent_settled')({},ctx);
 await assert.rejects(tools.get('memos_search_project_memory').execute('c',{query:'q'},undefined,undefined,ctx),/context/);
 await handlers.get('input')({source:'interactive',text:'next'},ctx);await handlers.get('before_agent_start')({},ctx);
 entries.push({id:'user2',type:'message',message:{role:'user',content:'next'}},{id:'assistant2',type:'message',message:{role:'assistant',content:[{type:'toolCall',id:'c',name:'memos_search_project_memory'}]}});
 await handlers.get('tool_call')({toolCallId:'c',toolName:'memos_search_project_memory'},ctx);
 await assert.rejects(tools.get('memos_search_project_memory').execute('c',{query:'must-not-borrow-new-token'},undefined,undefined,ctx),/context/);
 assert.equal(f.calls.length,1);
 await handlers.get('session_shutdown')({},ctx);
});
test('pi omits equivalent MCP details only for a single JSON text block',async()=>{
 const f=fixture('pi'),handlers=new Map<string,any>(),tools=new Map<string,any>();
 const entries:any[]=[],ctx={cwd:'/fixture',sessionManager:{getSessionId:()=> 's',getEntries:()=>entries,getBranch:()=>entries}};
 const name='memos_get_source_messages';
 const structuredContent={ok:false,error:{message:'unavailable'}};
 const block={type:'text',text:JSON.stringify({error:structuredContent.error,ok:false})};
 let content=[block];
 f.mcp.call=async()=>({content,structuredContent,isError:true});
 await piExtension({on(n,fn){handlers.set(n,fn);},registerTool(tool:any){tools.set(tool.name,tool);}},f.send,()=>({name:'bash',execute:async()=>({})}),f.mcp);
 await handlers.get('input')({source:'interactive',text:'q'},ctx);await handlers.get('before_agent_start')({},ctx);
 entries.push({id:'user',type:'message',message:{role:'user',content:'q'}},{id:'assistant',type:'message',message:{role:'assistant',content:[{type:'toolCall',id:'c',name}]}});
 await handlers.get('tool_call')({toolCallId:'c',toolName:name},ctx);
 const run=()=>tools.get(name).execute('c',{conversation_id:'source'},undefined,undefined,ctx);
 assert.deepEqual(await run(),{content,isError:true});
 for(const blocks of [[{type:'text',text:'{}'}],[{type:'text',text:'plain'}],[block,block],[{...block,type:'image'}]]){
  content=blocks;
  assert.deepEqual(await run(),{content,details:structuredContent,isError:true});
 }
 await handlers.get('session_shutdown')({},ctx);
});
test('OpenCode v2 wraps native tools with exact message/call ownership and cleans up registrations',async()=>{
 const f=fixture('opencode-v2'),hooks=new Map<string,any>(),toolHooks=new Map<string,any>(),tools=new Map<string,any>();let emit:(e:any)=>void=()=>{};
 let end:()=>void=()=>{};const stream={async *[Symbol.asyncIterator](){while(true){const e=await new Promise<any>(r=>{emit=r;end=()=>r(null);});if(!e)return;yield e;}}};
 const registration=()=>({async dispose(){}});
 const cleanup=await createPlugin(f.send,f.mcp).setup({location:{directory:'/fixture'},session:{async hook(n,fn){hooks.set(n,fn);return registration();}},tool:{async hook(n,fn){toolHooks.set(n,fn);return registration();},async transform(fn){fn({add(tool:any){tools.set(tool.name,tool);},remove(){}});return registration();}},event:{subscribe({signal}:any){signal.addEventListener('abort',()=>end());return stream;}}});
 await hooks.get('prompt')({sessionID:'s',messageID:'u',prompt:{text:'q'}});
 emit({type:'session.inbox.delivered',data:{sessionID:'s',inboxID:'u'}});await new Promise(r=>setImmediate(r));
 emit({type:'session.step.started',data:{sessionID:'s',assistantMessageID:'a'}});await new Promise(r=>setImmediate(r));
 await toolHooks.get('execute.before')({sessionID:'s',messageID:'a',id:'c',tool:'memos_search_project_memory'});
 const nested=await tools.get('memos_search_project_memory').execute({query:'nested'},{sessionID:'s',messageID:'a',id:'nested'});
 assert.match(nested.content,/memory/);
 const result=await tools.get('memos_search_project_memory').execute({query:'q'},{sessionID:'s',messageID:'a',id:'c'});
 assert.equal(f.calls[0].meta.context,'token:s:u');assert.match(result.content,/memory/);
 await assert.rejects(tools.get('memos_search_project_memory').execute({query:'q'},{sessionID:'s',messageID:'foreign',id:'c'}),/context/);
 await cleanup();
});
test('Copilot native pre-MCP hook merges private metadata using exact tool owner and rejects absent IDs',async()=>{
 const events=[{id:'start',parentId:null,type:'session.start',data:{sessionId:'s',context:{cwd:'/fixture'}}},{id:'hs',parentId:'start',type:'hook.start',data:{hookType:'userPromptTransformed',hookInvocationId:'submission',input:{sessionId:'s',cwd:'/fixture',timestamp:1}}},{id:'he',parentId:'hs',type:'hook.end',data:{hookType:'userPromptTransformed',hookInvocationId:'submission',success:true,output:{}}},{id:'user',parentId:'he',type:'user.message',data:{messageId:'user-message',content:'q'}},{id:'assistant',parentId:'user',type:'assistant.message',data:{originatingMessageId:'user-message',toolRequests:[{toolCallId:'c',name:'search_project_memory'}]}}];
 const requests:any[]=[];const hooks=copilotMcpHooks(async()=>events,async<T>(path:string,body:any)=>{requests.push({path,body});return{context:'verified-token'} as T;});
 const result=await hooks.onPreMcpToolCall({serverName:'memos',toolName:'search_project_memory',toolCallId:'c',arguments:{query:'q'},_meta:{trace:'keep'}},{sessionId:'s'});
 assert.deepEqual(result,{metaToUse:{trace:'keep',agentType:'copilot-cli',context:'verified-token'}});
 assert.equal(requests[0].body.nativeTurnId,'userPromptTransformed:invocation:submission');
 assert.equal(await hooks.onPreMcpToolCall({serverName:'other'},{sessionId:'s'}),undefined);
 assert.deepEqual(await hooks.onPreMcpToolCall({serverName:'memos',toolName:'search_project_memory'},{sessionId:'s'}),{metaToUse:{agentType:'copilot-cli',context:''}});
});

test('all four native identities travel through real stdio MCP and reject cross-Agent and expired tokens',async t=>{
 const {mkdtemp,mkdir,rm}=await import('node:fs/promises'),{join}=await import('node:path'),{once}=await import('node:events');
 const {PluginService}=await import('../helpers/configured-service.ts');const {createLocalServer}=await import('../../src/server/http.ts');
 const home=await mkdtemp('/tmp/memos-four-stdio-');t.after(()=>rm(home,{recursive:true,force:true}));
 const service=new PluginService(join(home,'data'),{home,codexRoots:[]});service.configure({apiKey:'fixture'});t.after(()=>service.stop());
 service.cloud.call=async<T>()=>({content:'',topic_detail_list:[]} as T);
 const cloud:any[]=[];service.cloud.callRaw=async<T>(_endpoint:string,body:any)=>{cloud.push(body);return {project_detail_list:{topics:[{id:'topic',space_id:body.space_ids[0]}]}} as T;};
 const server=createLocalServer(service);server.listen(0,'127.0.0.1');await once(server,'listening');const address=server.address() as any;
 t.after(()=>new Promise<void>(r=>server.close(()=>r())));
 const {StdioMcpClient}=await import('../../src/mcp/client.ts');const entry=new URL('../../src/mcp/server.ts',import.meta.url).pathname;
 const tokens=new Map<string,string>(),bridges=new Map<string,ReturnType<typeof createNativeMcp>>();
 for(const agent of ['copilot-cli','opencode-v1','opencode-v2','pi']){
  const cwd=join(home,agent);await mkdir(cwd);service.store.bindProject(agent,cwd,'space-'+agent,service.config.value.baseUrl,agent);
  const token=(await service.createContext({agentType:agent,nativeSessionId:'same-session',nativeTurnId:'one',cwd,event:'turn-start'})).mcpContext;tokens.set(agent,token);
  const client=new StdioMcpClient({command:process.execPath,args:[entry,'--agent',agent],env:{...process.env,MEMOS_PM_URL:`http://127.0.0.1:${address.port}`,MEMOS_PM_DATA_DIR:join(home,'data'),COPILOT_AGENT_SESSION_ID:undefined}});
  const bridge=createNativeMcp(agent,client);bridges.set(agent,bridge);t.after(()=>bridge.close());
 }
 const results=await Promise.all([...bridges].map(async([agent,bridge])=>[agent,await bridge.call('search_project_memory',{query:'business-only'},tokens.get(agent)!)] as const));
 for(const [agent,result] of results)assert.equal(result.structuredContent.data.project_detail_list.topics[0].space_id,'space-'+agent);
 const wrong=await bridges.get('pi')!.call('search_project_memory',{query:'cross-agent'},tokens.get('copilot-cli')!);assert.equal(wrong.isError,true);
 await service.createContext({agentType:'pi',nativeSessionId:'same-session',nativeTurnId:'two',cwd:join(home,'pi'),event:'turn-start'});
 const stale=await bridges.get('pi')!.call('search_project_memory',{query:'old-turn'},tokens.get('pi')!);assert.equal(stale.isError,true);assert.equal(stale.structuredContent.error.code,'CONTEXT_EXPIRED');assert.equal(cloud.length,4);
});

test('installation owns native entrypoints and disables duplicate direct registrations for OpenCode and pi',async t=>{
 const {mkdtemp,readFile,rm}=await import('node:fs/promises'),{join}=await import('node:path');
 const {installAdapter,uninstallAdapter}=await import('../../src/adapters/installer.ts');
 const home=await mkdtemp('/tmp/memos-four-install-');t.after(()=>rm(home,{recursive:true,force:true}));
 for(const id of ['copilot-cli','opencode-v1','opencode-v2','pi']){
  const root=join(home,id);await installAdapter(id,{home:root,cwd:root});
  const manifest=JSON.parse(await readFile(join(root,'.memos-project-memory/adapters',id+'.json'),'utf8'));
  if(id==='copilot-cli'){
   const path=join(root,'.copilot/extensions/memos-project-memory/extension.mjs');
   assert.match(await readFile(path,'utf8'),/joinSession/);assert.ok(manifest.files.some((file:any)=>file.path===path));
   await uninstallAdapter(id,{home:root});await assert.rejects(readFile(path),{code:'ENOENT'});
  }else{
   assert.equal(manifest.mcpConfig.entry.enabled,false);
   const path=manifest.files.find((file:any)=>file.path.endsWith('/memos-project-memory.ts'))?.path;
   const wrapper=manifest.files.find((file:any)=>/memos-project-memory\.(?:ts|js)$/.test(file.path))?.path;
   assert.ok(wrapper??path);
   if(id==='opencode-v1')assert.match(await readFile(wrapper,'utf8'),/schema:tool.schema/);
   if(id==='pi')assert.match(await readFile(wrapper,'utf8'),/createBashToolDefinition/);
  }
 }
});

test('pi consumes an oversized trace once without erasing either current tool identity',async()=>{
 const f=fixture('pi'),handlers=new Map<string,any>(),tools=new Map<string,any>(),entries:any[]=[];
 const received:string[]=[];
 const send=Object.assign(async(event:any)=>{
  for(const record of event.records??[]){
   received.push(record.sourceId);
   if(record.sourceId==='entry:large')throw Object.assign(new Error('Capture exceeds capacity'),{code:'CAPTURE_TOO_LARGE'});
  }
  return f.send(event);
 },{activation:f.send.activation,createContext:f.send.createContext});
 await piExtension({on(n,fn){handlers.set(n,fn);},registerTool(tool:any){tools.set(tool.name,tool);}},send,
  (cwd,options)=>({name:'bash',execute:async()=>options?.spawnHook?.({cwd,command:'memos messages',env:{}}).env.MEMOS_PM_BIND_CONTEXT}),f.mcp);
 const ctx={cwd:'/fixture',sessionManager:{getSessionId:()=> 's',getEntries:()=>entries,getBranch:()=>entries}};
 await handlers.get('input')({source:'interactive',text:'q'},ctx);await handlers.get('before_agent_start')({},ctx);
 entries.push({id:'user',type:'message',message:{role:'user',content:'q'}},
  {id:'large',type:'message',message:{role:'toolResult',content:'oversized'}},
  {id:'after',type:'message',message:{role:'assistant',content:[{type:'toolCall',id:'bash',name:'bash'},{type:'toolCall',id:'mcp',name:'memos_search_project_memory'}]}});
 await handlers.get('context')({messages:[]},ctx);
 for(const [toolName,toolCallId] of [['bash','bash'],['memos_search_project_memory','mcp']])await handlers.get('tool_call')({toolName,toolCallId},ctx);
 assert.equal(await tools.get('bash').execute('bash',{},undefined,undefined,ctx),'cli-only');
 await tools.get('memos_search_project_memory').execute('mcp',{query:'after'},undefined,undefined,ctx);
 assert.match(f.calls[0].meta.context,/^token:s:/);
 assert.deepEqual(received,['entry:user','entry:large','entry:after']);
 await handlers.get('session_shutdown')({},ctx);
});
