import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp,rm } from 'node:fs/promises';
import { join } from 'node:path';
import { profiles } from '../../src/adapters/registry.ts';
import { resolveMcpContext } from '../../src/mcp/context.ts';
import { mcpToolContext } from '../../src/mcp/identity.ts';
import { PluginService } from '../helpers/configured-service.ts';

test('the public resolver accepts every adapter’s exact identity result and pins the installed Agent',async()=>{
 for(const profile of profiles){
  const requests:any[]=[];
  const request=async(path:string,body:any)=>{requests.push({path,body});return {context:'verified'};};
  const identity={agentType:profile.id,nativeSessionId:'session',nativeTurnId:'turn'};
  assert.equal(await resolveMcpContext(identity,profile.id,{},request),'verified',profile.id);
  assert.equal(requests[0].body.agentType,profile.id);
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
 const token=(await service.createContext(input)).createContext;
 const request=async(_path:string,body:any)=>service.bindContext(body);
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
 const token=(await service.createContext(identity)).createContext;
 assert.deepEqual(await mcpToolContext(service,{agentType:'claude-code',nativeSessionId:'s',toolCallId:'call',context:token}),{context:token});
 const request=async(path:string,body:any)=>path==='/api/mcp-context'?mcpToolContext(service,body):service.bindContext(body);
 const meta={'claudecode/toolUseId':'call'};
 assert.equal(await resolveMcpContext(meta,'claude-code',{CLAUDE_CODE_SESSION_ID:'s'},request),token);
 assert.equal(await resolveMcpContext(meta,'claude-code',{CLAUDE_CODE_SESSION_ID:'other'},request),'');
 assert.equal((await mcpToolContext(service,{agentType:'qwen-code',nativeSessionId:'s',toolCallId:'call',context:token})).context,'');
 const next=(await service.createContext({...identity,nativeTurnId:'two'})).createContext;
 assert.equal(await resolveMcpContext(meta,'claude-code',{CLAUDE_CODE_SESSION_ID:'s'},request),'');
 assert.equal((await mcpToolContext(service,{agentType:'claude-code',nativeSessionId:'s',toolCallId:'call',context:next})).context,'');
});
