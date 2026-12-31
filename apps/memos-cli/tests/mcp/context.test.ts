import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp,rm } from 'node:fs/promises';
import { join } from 'node:path';
import { profiles } from '../../src/adapters/registry.ts';
import { resolveMcpContext } from '../../src/mcp/context.ts';
import { mcpToolContext } from '../../src/mcp/identity.ts';
import { PluginService } from '../helpers/configured-service.ts';

test('the public resolver pins the installed Agent and enforces its MCP identity protocol',async()=>{
 for(const profile of profiles){
  const requests:any[]=[];
  const request=async(path:string,body:any)=>{requests.push({path,body});return {context:'verified'};};
  const identity={agentType:profile.id,nativeSessionId:'session',nativeTurnId:'turn'};
  const context=await resolveMcpContext(identity,profile.id,{},request);
  if(profile.id==='claude-cowork'){
   // Desktop associates a registered toolUseId with the CLI session. A caller
   // supplying only a session and turn cannot stand in for that association.
   assert.equal(context,'');
   assert.equal(requests.length,0);
  }else{
   assert.equal(context,'verified',profile.id);
   assert.equal(requests[0].body.agentType,profile.id);
  }
  assert.equal(await resolveMcpContext({...identity,agentType:'another-agent'},profile.id,{},request),'');
  const before=requests.length;
  assert.equal(await resolveMcpContext({},profile.id,{},request),'');assert.equal(requests.length,before);
 }
});
test('adapter tokens are checked against their installed Agent and optional native identity',async()=>{
 const calls:any[]=[];
 const request=async(_path:string,body:any)=>{calls.push(body);return{context:body.agentType==='cline-cli'&&body.context==='cline-token'&&body.nativeSessionId!=='wrong'?'cline-token':''};};
 assert.equal(await resolveMcpContext({context:'cline-token',nativeSessionId:'session'},'cline-cli',{},request),'cline-token');
 assert.equal(await resolveMcpContext({context:'cline-token'},'deepseek-harness',{},request),'');
 assert.equal(await resolveMcpContext({context:'cline-token',nativeSessionId:'wrong'},'cline-cli',{},request),'');
});
test('native MCP metadata cannot be overridden by conflicting adapter identity or a token',async()=>{
 let calls=0;const request=async()=>{calls++;return{context:'verified'};};
 const codex={threadId:'s','x-codex-turn-metadata':{turn_id:'t'}};
 assert.equal(await resolveMcpContext({...codex,context:'token',nativeSessionId:'other'},'codex-cli',{},request),'');
 assert.equal(await resolveMcpContext({...codex,context:'token',nativeTurnId:'other'},'codex-cli',{},request),'');
 assert.equal(await resolveMcpContext({context:'token',nativeSessionId:'other'},'claude-code',{CLAUDE_CODE_SESSION_ID:'s'},request),'');
 assert.equal(calls,0);
});
test('Qwen ACP invocation metadata resolves exact sessions and turns and rejects stale or conflicting calls',async t=>{
 const home=await mkdtemp('/tmp/memos-qwen-mcp-context-');t.after(()=>rm(home,{recursive:true,force:true}));
 const service=new PluginService(join(home,'data'),{home,codexRoots:[]});t.after(()=>service.stop());service.configure({apiKey:'fixture'});
 service.store.bindProject('project',home,'space',service.config.value.baseUrl,'qwen-code');
 const input={agentType:'qwen-code',nativeSessionId:'s',nativeTurnId:'one',cwd:home,event:'turn-start' as const};
 const token=(await service.createContext(input)).mcpContext;
 const request=async(_path:string,body:any)=>service.bindMcpContext(body);
 const meta={'qwen-code/invocation':{version:1,sessionId:'s',promptId:'one'}};
 assert.equal(await resolveMcpContext(meta,'qwen-code',{},request),token);
 assert.equal(await resolveMcpContext(meta,'claude-code',{},request),'');
 assert.equal(await resolveMcpContext({...meta,nativeSessionId:'wrong'},'qwen-code',{},request),'');
 assert.equal(await resolveMcpContext({'qwen-code/invocation':{version:2,sessionId:'s',promptId:'one'},context:token},'qwen-code',{},request),'');
 await service.createContext({...input,nativeTurnId:'two'});
 assert.equal(await resolveMcpContext(meta,'qwen-code',{},request),'');
});
test('Claude MCP toolUseId resolves the pre-tool snapshot, while cross-session, stale and reused calls fail closed',async t=>{
 const home=await mkdtemp('/tmp/memos-claude-mcp-context-');t.after(()=>rm(home,{recursive:true,force:true}));
 const service=new PluginService(join(home,'data'),{home,codexRoots:[]});t.after(()=>service.stop());
 service.configure({apiKey:'fixture'});
 service.store.bindProject('project',home,'space',service.config.value.baseUrl,'claude-code');
 const identity={agentType:'claude-code',nativeSessionId:'s',nativeTurnId:'one',cwd:home,event:'turn-start' as const};
 const token=(await service.createContext(identity)).mcpContext;
 assert.deepEqual(await mcpToolContext(service,{agentType:'claude-code',nativeSessionId:'s',toolCallId:'call',context:token}),{context:token});
 const request=async(path:string,body:any)=>path==='/api/mcp-context'?mcpToolContext(service,body):service.bindMcpContext(body);
 const meta={'claudecode/toolUseId':'call'};
 assert.equal(await resolveMcpContext(meta,'claude-code',{CLAUDE_CODE_SESSION_ID:'s'},request),token);
 assert.equal(await resolveMcpContext(meta,'claude-code',{CLAUDE_CODE_SESSION_ID:'other'},request),'');
 assert.equal((await mcpToolContext(service,{agentType:'qwen-code',nativeSessionId:'s',toolCallId:'call',context:token})).context,'');
 const next=(await service.createContext({...identity,nativeTurnId:'two'})).mcpContext;
 assert.equal(await resolveMcpContext(meta,'claude-code',{CLAUDE_CODE_SESSION_ID:'s'},request),'');
 assert.equal((await mcpToolContext(service,{agentType:'claude-code',nativeSessionId:'s',toolCallId:'call',context:next})).context,'');
});

test('ZCode MCP binds the host session and turn from either copy and rejects stale or foreign contexts',async t=>{
 const home=await mkdtemp('/tmp/memos-zcode-mcp-context-');t.after(()=>rm(home,{recursive:true,force:true}));
 const service=new PluginService(join(home,'data'),{home,codexRoots:[]});t.after(()=>service.stop());
 service.configure({apiKey:'fixture'});
 service.store.bindProject('project',home,'space',service.config.value.baseUrl,'zcode');
 const input={agentType:'zcode',nativeSessionId:'s',nativeTurnId:'one',cwd:home,event:'turn-start' as const};
 const token=(await service.createContext(input)).mcpContext;
 const other=(await service.createContext({...input,nativeSessionId:'other'})).mcpContext;
 assert.ok(token && other && token!==other);
 const request=async(path:string,body:any)=>{
  assert.equal(path,'/api/mcp-bind-context');
  return service.bindMcpContext(body);
 };
 const fields={session_id:'s',turn_id:'one',trace_id:'trace',root_session_id:'root'};
 const nested={'com.zcode/request-context':fields};
 const mirrored={...fields,...nested,progressToken:1};
 for(const meta of [fields,nested,mirrored,{...mirrored,context:token}])
  assert.equal(await resolveMcpContext(meta,'zcode',{},request),token);
 assert.equal(await resolveMcpContext(mirrored,'claude-code',{},request),'');
 assert.equal(await resolveMcpContext({...fields,session_id:'unknown'},'zcode',{},request),'');
 assert.equal(await resolveMcpContext({...mirrored,context:other},'zcode',{},request),'');
 const next=(await service.createContext({...input,nativeTurnId:'two'})).mcpContext;
 assert.equal(await resolveMcpContext(mirrored,'zcode',{},request),'');
 assert.equal(await resolveMcpContext({...fields,turn_id:'two'},'zcode',{},request),next);
});

test('ZCode MCP fails closed on partial, malformed or conflicting identities even with a token',async()=>{
 const pair={session_id:'s',turn_id:'t'};
 const mirror=(value:unknown)=>({'com.zcode/request-context':value});
 const rejectRequest=async()=>assert.fail('invalid host metadata must not reach the binding service');
 for(const meta of [
  {session_id:'s'},{turn_id:'t'},mirror(null),mirror([]),mirror('s'),
  {session_id:'s',...mirror({turn_id:'t'})},
  {...pair,...mirror({})},{...pair,...mirror({...pair,session_id:'other'})},
  {...pair,...mirror({...pair,turn_id:'other'})},{...pair,turn_id:42},{...pair,session_id:'   '},
  {...pair,nativeSessionId:'other'},{...pair,nativeTurnId:'other'},{...pair,sessionId:'other'},
  {...pair,turnId:'other'},{...pair,agentType:'other'},
 ])assert.equal(await resolveMcpContext({...meta,context:'token'},'zcode',{},rejectRequest),'');
});
