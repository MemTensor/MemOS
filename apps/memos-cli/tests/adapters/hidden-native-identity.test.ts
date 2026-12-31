import test from 'node:test';
import assert from 'node:assert/strict';
import { nativeMemos, nativeContextEnvironment } from '../../src/adapters/_shared/native-memos-tool.ts';
import { createHooks } from '../../src/adapters/opencode-v1/extension/index.ts';
import { createPlugin as clinePlugin } from '../../src/adapters/cline-cli/extension/index.ts';
import piExtension from '../../src/adapters/pi/extension/index.ts';
import type { AgentEvent, EventResult } from '../../src/adapters/types.ts';
import type { Send } from '../../src/adapters/opencode-v1/extension/bridge.ts';
import type { Request } from '../../src/cli/run.ts';

function transport() {
 const events:AgentEvent[]=[];
 const send=Object.assign(async(event:AgentEvent)=>{
  events.push(event);
  return {sessionId:'local',conversationId:event.turnKey??null,overview:'',context:'',retrieval:{status:'FOUND',content:'PERSONAL\nPROJECT'}} as EventResult;
 },{activation:async()=>true,createContext:async(identity:Record<string,any>)=>({createContext:identity.event==='turn-start'?`token:${identity.nativeSessionId}:${identity.nativeTurnId??identity.turnKey}`:''})}) as Send;
 return {send,events};
}
const user=(id:string)=>({id,role:'user',content:[{type:'text',text:'same question'}],createdAt:1796893800000});

test('native memos uses private token and rejects route override, preserving provenance conversation ID',async()=>{
 const inherited={PATH:'/bin',QWEN_CODE_CLI:'/outer/qwen',CODEX_THREAD_ID:'outer'};
 const privateEnv=nativeContextEnvironment(inherited,'fixed-token');
 assert.equal(privateEnv.QWEN_CODE_CLI,undefined);assert.equal(privateEnv.CODEX_THREAD_ID,undefined);
 assert.equal(privateEnv.MEMOS_PM_BIND_CONTEXT,'fixed-token');assert.equal(inherited.QWEN_CODE_CLI,'/outer/qwen');
 const calls:Array<{path:string;body:any}>=[];
 const request:Request=async<T>(path:string,body:unknown)=>{calls.push({path,body});if(path==='/api/bind-context')return {context:(body as any).context} as T;return {ok:true,status:'FOUND',data:{content:'memory'},error:null} as T;};
 assert.equal((await nativeMemos(['search','question'],'fixed-token',request)).status,'FOUND');
 assert.deepEqual(calls.at(-1),{path:'/api/search',body:{context:'fixed-token',query:'question'}});
 for(const args of [['search','q','--session-id','foreign'],['search','q','--conversation-id=foreign'],['space','create','--context','foreign'],['add','q','--conversation-id','foreign']])assert.equal((await nativeMemos(args,'fixed-token',request)).status,'INVALID_INPUT');
 const before=calls.length;assert.equal((await nativeMemos(['search','q'],'',request)).status,'CONTEXT_MISSING');assert.equal(calls.length,before);
 await nativeMemos(['messages','--conversation-id','source-conversation'],'fixed-token',request);
 assert.equal(calls.at(-1)?.body.input.conversation_id,'source-conversation');
 assert.equal(JSON.stringify(calls.at(-1)).includes('session-id'),false);
});

test('OpenCode snapshots original tool parent, never replacing a delayed call with latest turn',async()=>{
 const t=transport();let history:any[]=[];
 const hooks=await createHooks({directory:'/fixture',client:{session:{async messages(){return {data:history};}}}},t.send);
 await hooks['chat.message']({sessionID:'s'},{message:user('u1'),parts:[{type:'text',text:'same question'}]});
 history=[{info:user('u1'),parts:[]},{info:{id:'a1',role:'assistant',parentID:'u1'},parts:[{type:'tool',callID:'call1'}]}];
 await hooks['tool.execute.before']({sessionID:'s',callID:'call1',tool:'bash'},{args:{command:'memos search q'}});
 await hooks['chat.message']({sessionID:'s'},{message:user('u2'),parts:[{type:'text',text:'same question'}]});
 const out={env:{} as Record<string,string|undefined>};await hooks['shell.env']({sessionID:'s',callID:'call1',cwd:'/fixture'},out);
 assert.equal(out.env.MEMOS_PM_BIND_CONTEXT,'');
 const missing={env:{MEMOS_PM_BIND_CONTEXT:'inherited'} as Record<string,string|undefined>};await hooks['shell.env']({sessionID:'s',cwd:'/fixture'},missing);assert.equal(missing.env.MEMOS_PM_BIND_CONTEXT,'');
 await hooks['tool.execute.before']({sessionID:'s',callID:'unknown',tool:'bash'},{args:{command:'memos search q'}});
 const late={env:{} as Record<string,string|undefined>};await hooks['shell.env']({sessionID:'s',callID:'unknown',cwd:'/fixture'},late);assert.equal(late.env.MEMOS_PM_BIND_CONTEXT,'');
});

test('Pi rejects stale call identity without changing the command or process environment',async()=>{
 const t=transport(),callbacks=new Map<string,Function>();let registered:any;const spawned:any[]=[];
 const factory=(cwd:string,options:any={})=>({name:'bash',label:'bash',description:'bash',parameters:{},execute:async(_id:string,params:any)=>{const spawn=options.spawnHook?.({command:params.command,cwd,env:{PATH:'/bin',MEMOS_PM_SESSION_ID:'stale',CODEX_THREAD_ID:'foreign'}});spawned.push(spawn);return {content:[{type:'text',text:'ok'}]};}});
 await piExtension({on(name,fn){callbacks.set(name,fn);},registerTool(tool:any){registered=tool;}},t.send,factory);
 const entries:any[]=[];const ctx={cwd:'/fixture',sessionManager:{getSessionId:()=> 's',getEntries:()=>entries,getBranch:()=>entries}};
 await callbacks.get('input')!({source:'interactive',text:'same'},ctx);await callbacks.get('before_agent_start')!({},ctx);
 entries.push({id:'native-user1',type:'message',message:{role:'user',content:'same'}},{id:'native-assistant1',type:'message',message:{role:'assistant',content:[{type:'toolCall',id:'old',name:'bash'}]}});
 await callbacks.get('tool_call')!({toolName:'bash',toolCallId:'old'},ctx);
 await callbacks.get('input')!({source:'interactive',text:'same'},ctx);await callbacks.get('before_agent_start')!({},ctx);
 const envBefore={...process.env};await registered.execute('old',{command:'memos search q'},undefined,undefined,ctx);
 assert.equal(spawned[0].command,'memos search q');assert.equal(spawned[0].env.MEMOS_PM_BIND_CONTEXT,'');assert.equal(spawned[0].env.PATH,'/bin');assert.equal(spawned[0].env.MEMOS_PM_SESSION_ID,undefined);assert.equal(spawned[0].env.CODEX_THREAD_ID,undefined);assert.ok(Object.keys(process.env).length===Object.keys(envBefore).length&&Object.entries(envBefore).every(([key,value])=>process.env[key]===value),'global environment changed');
 await registered.execute('uncorrelated',{command:'pwd'},undefined,undefined,ctx);
 assert.equal(spawned[1].command,'pwd');assert.equal(spawned[1].env.MEMOS_PM_BIND_CONTEXT,'');
 entries.push({id:'native-user2',type:'message',message:{role:'user',content:'same'}},{id:'native-assistant2',type:'message',message:{role:'assistant',content:[{type:'toolCall',id:'cancelled',name:'bash'}]}});
 await callbacks.get('tool_call')!({toolName:'bash',toolCallId:'cancelled'},ctx);await callbacks.get('agent_settled')!({},ctx);
 await registered.execute('cancelled',{command:'pwd'},undefined,undefined,ctx);assert.equal(spawned[2].env.MEMOS_PM_BIND_CONTEXT,'');
});

test('Cline run completion keeps same user turn alive for continuation and native tools',async()=>{
 const t=transport();let tool:any;const plugin=clinePlugin(t.send);
 plugin.setup({registerTool(value:any){tool=value;}},{session:{sessionId:'native'},cwd:'/fixture'});
 const first={agentId:'a',runId:'run1',messages:[user('u1')]};await plugin.hooks.beforeRun({snapshot:first});
 await plugin.hooks.afterRun({snapshot:first,result:{status:'completed',messages:first.messages}});
 assert.equal(t.events.filter(e=>e.event==='turn-end').length,0);
 const continued={...first,runId:'run2'};await plugin.hooks.beforeRun({snapshot:continued});
 assert.equal(t.events.filter(e=>e.event==='turn-start').length,1);assert.ok(tool);
 await plugin.hooks.beforeTool({snapshot:continued,toolCall:{toolCallId:'call1',toolName:'memos'},input:{args:['search','q']}});
 const valid={sessionId:'native',agentId:'a',runId:'run2',snapshot:continued,toolCallId:'call1'};
 assert.equal((await tool.execute({args:['search','q']},{...valid,agentId:'foreign-agent'})).status,'CONTEXT_MISSING');
 assert.equal((await tool.execute({args:['search','q']},{...valid,snapshot:{...continued,runId:'foreign-run'}})).status,'CONTEXT_MISSING');
 assert.equal((await tool.execute({args:['search','q']},{...valid,snapshot:{...continued,messages:[user('foreign-user')]}})).status,'CONTEXT_MISSING');
 await plugin.hooks.beforeTool({snapshot:continued,toolCall:{toolCallId:'cancelled',toolName:'memos'},input:{args:['search','q']}});
 await plugin.hooks.afterRun({snapshot:continued,result:{status:'aborted',messages:continued.messages}});
 assert.equal((await tool.execute({args:['search','q']},{...valid,toolCallId:'cancelled'})).status,'CONTEXT_MISSING');
 assert.equal(t.events.filter(e=>e.event==='turn-end').length,0);
 await plugin.hooks.beforeRun({snapshot:{...continued,runId:'run3',messages:[user('u2')]}});
 assert.equal(t.events.filter(e=>e.event==='turn-end').length,1);
 const response=await tool.execute({args:['search','q']},{sessionId:'wrong',snapshot:continued,toolCallId:'call1'});
 assert.equal(response.status,'CONTEXT_MISSING');
});


test('native memos validates stale tokens before even account-scoped commands',async()=>{
 const paths:string[]=[];const request:Request=async<T>(path:string)=>{paths.push(path);return {context:''} as T;};
 const result=await nativeMemos(['space','list','--scope','account'],'expired-token',request);
 assert.equal(result.status,'CONTEXT_MISSING');assert.deepEqual(paths,['/api/bind-context']);
});

test('empty hidden carrier blocks CLI search rather than falling back to personal memory',async()=>{
 const {run}=await import('../../src/cli/run.ts');const calls:string[]=[];
 const request:Request=async<T>(path:string)=>{calls.push(path);return {ok:true,status:'FOUND',data:{content:'unwanted personal'},error:null} as T;};
 const result=await run(['search','q'],request,{MEMOS_PM_BIND_CONTEXT:''});
 assert.equal(result.status,'CONTEXT_MISSING');assert.deepEqual(calls,[]);
});


test('OpenCode scopes equal native call IDs to independent sessions sharing a directory',async()=>{
 const t=transport(),history=new Map<string,any[]>();const hooks=await createHooks({directory:'/fixture',client:{session:{async messages(input:any){return {data:history.get(input.path.id)};}}}},t.send);
 for(const sid of ['A','B']){
  await hooks['chat.message']({sessionID:sid},{message:user('same-user-id'),parts:[{type:'text',text:'same question'}]});
  history.set(sid,[{info:user('same-user-id'),parts:[]},{info:{id:'assistant',role:'assistant',parentID:'same-user-id'},parts:[{type:'tool',callID:'same-call-id'}]}]);
 }
 await Promise.all(['A','B'].map(sessionID=>hooks['tool.execute.before']({sessionID,callID:'same-call-id',tool:'bash'},{args:{command:'pwd'}})));
 for(const sessionID of ['A','B']){const output={env:{} as Record<string,string|undefined>};await hooks['shell.env']({sessionID,callID:'same-call-id',cwd:'/fixture'},output);assert.equal(output.env.MEMOS_PM_BIND_CONTEXT,`token:${sessionID}:same-user-id`);}
});

test('native tool results retain business provenance but remove legacy current-route fields',async()=>{
 const request:Request=async<T>(path:string,body:any)=>path==='/api/bind-context'?{context:body.context} as T:{ok:true,status:'FOUND',data:{content:'memory',sessionId:'hidden-session',conversationId:'hidden-turn',createContext:'hidden-token',mcpContext:'hidden-mcp-token',conversation_id:'source-conversation'},identifiers:'hidden-identifiers',error:null} as T;
 const result=await nativeMemos(['messages','--conversation-id','source-conversation'],'fixed-token',request);
 assert.equal((result.data as any).conversation_id,'source-conversation');assert.doesNotMatch(JSON.stringify(result),/hidden-/);
});

test('Cline session disposal closes and uploads the final user turn without a following prompt',async t=>{
 const {mkdtemp,rm}=await import('node:fs/promises'),{join}=await import('node:path');
 const {PluginService,accountSpaces}=await import('../helpers/configured-service.ts');
 const directory=await mkdtemp('/tmp/memos-cline-dispose-');const service=new PluginService(join(directory,'data'),{home:join(directory,'home'),codexRoots:[]});
 t.after(async()=>{await service.stop();await rm(directory,{recursive:true,force:true});});
 service.configure({apiKey:'fixture-only',paused:false});service.store.setSpaceDomains(service.config.value.baseUrl,'fixture-space',['编程']);
 accountSpaces(service, 'fixture-space');
 service.store.bindProject('fixture',directory,'fixture-space',service.config.value.baseUrl,'cline-cli');
 const uploads:any[]=[];
 service.cloud.call=async<T>(endpoint:string,input:any):Promise<T>=>{
  if(endpoint==='search/memory')return {content:'PERSONAL\nPROJECT'} as T;
  if(endpoint==='get/memory')return {topic_detail_list:[]} as T;
  if(endpoint==='get/status')return {status:'completed',memory_views:{project:{memory_ids:[]}}} as T;
  assert.equal(endpoint,'add/message');uploads.push(input);return {success:true,task_id:'fixture-upload',status:'running'} as T;
 };
 const send=Object.assign((event:AgentEvent)=>service.event(event),{activation:async()=>true,createContext:(identity:any)=>service.createContext(identity),delivered:async()=>{}}) as Send;
 let dispose:undefined|(()=>Promise<void>);const plugin=clinePlugin(send);
 plugin.setup({registerTool(){}},{session:{sessionId:'dispose-session'},cwd:directory,onDispose(callback:()=>Promise<void>){dispose=callback;}});
 assert.equal(typeof dispose,'function');
 const lastUser={...user('last-user'),createdAt:Date.now()+1};
 const first={agentId:'dispose-agent',runId:'final-run',messages:[lastUser]};await plugin.hooks.beforeRun({snapshot:first});
 const answer={id:'last-answer',role:'assistant',content:[{type:'text',text:'final answer'}],createdAt:Date.now()+2};
 await plugin.hooks.afterModel({snapshot:first,assistantMessage:answer});
 await plugin.hooks.afterRun({snapshot:first,result:{status:'completed',messages:[lastUser,answer]}});
 const turn=service.store.row('SELECT id,completedAt FROM turns')!;assert.equal(turn.completedAt,null);assert.equal(service.store.rows('SELECT id FROM batches').length,0);
 await dispose!();await dispose!();
 assert.ok(service.store.row('SELECT completedAt FROM turns WHERE id=?',String(turn.id))?.completedAt);
 assert.equal(service.store.rows('SELECT id FROM turns').length,1);assert.equal(service.store.rows('SELECT id FROM batches').length,1);
 assert.equal(service.store.row('SELECT current FROM create_contexts WHERE nativeTurnId=?','last-user')?.current,0);
 await service.sync();assert.equal(uploads.length,1);
 assert.deepEqual(uploads[0].messages.map((message:any)=>message.role),['user','assistant']);
 assert.match(JSON.stringify(uploads[0].messages),/final answer/);
 assert.equal(uploads[0].messages[1].chat_time,new Date(answer.createdAt).toISOString());
 await assert.rejects(plugin.hooks.beforeRun({snapshot:first}),/cannot be resolved/);
});
