import test from 'node:test';import assert from 'node:assert/strict';
import { hostShellHook, hostShellCommand } from '../../src/adapters/_shared/shell.ts';
import { ShellCalls } from '../../src/server/shell-calls.ts';
import type { Request } from '../../src/cli/run.ts';

test('shared shell receipts isolate equal call IDs across hosts and keep Codex compatibility',async()=>{
 const calls=new ShellCalls(async input=>({context:typeof input.context==='string'?input.context:`${input.agentType}:${input.nativeTurnId}`}));
 for(const agentType of ['cursor-cli','grok-build'])assert.equal((await calls.register({agentType,sessionId:'s',turnId:'u',callId:'c',args:['search','q']})).registered,true);
 assert.equal((await calls.redeem({agentType:'cursor-cli',sessionId:'s',callId:'c',args:['search','other']})).context,'');
 assert.equal((await calls.redeem({agentType:'cursor-cli',sessionId:'s',callId:'c',args:['search','q']})).context,'cursor-cli:u');
 assert.equal((await calls.redeem({agentType:'cursor-cli',sessionId:'s',callId:'c',args:['search','q']})).context,'');
 assert.equal((await calls.redeem({agentType:'grok-build',sessionId:'s',callId:'c',args:['search','q']})).context,'grok-build:u');
 assert.equal((await calls.register({sessionId:'s',turnId:'u',callId:'codex',args:['search','q']})).registered,true);
 assert.equal((await calls.redeem({sessionId:'s',callId:'codex',args:['search','q']})).context,'codex-cli:u');
});

test('Cursor hook rewrites only a literal business command, and CLI redeems its private receipt',async()=>{
 const calls:any[]=[];const request:Request=async<T>(path:string,body:any)=>{calls.push({path,body});return (path==='/api/shell-call'?{registered:true}:path==='/api/shell-context'?{context:'private-token'}:path==='/api/bind-context'?{context:body.context}:{ok:true,status:'FOUND',data:{content:'memory'},error:null})as T;};
 const input={conversation_id:'session',generation_id:'user-turn',tool_use_id:'call',tool_name:'Shell',tool_input:{command:"memos search 'question' --format json"}};
 const output:any=await hostShellHook('cursor-cli','preToolUse',input,request);
 assert.equal(output.permission,'allow');assert.doesNotMatch(JSON.stringify(output),/private-token/);
 const carrier=/MEMOS_PM_TOOL_CALL='([^']+)' /.exec(output.updated_input.command)![1]!;
 assert.deepEqual(JSON.parse(carrier),{agentType:'cursor-cli',sessionId:'session',callId:'call'});
 const result=await hostShellCommand(['search','question','--format','json'],{MEMOS_PM_TOOL_CALL:carrier},request);
 assert.equal(result?.status,'FOUND');assert.deepEqual(calls[0].body,{agentType:'cursor-cli',sessionId:'session',turnId:'user-turn',callId:'call',args:['search','question','--format','json']});
 for(const command of ['memos search "$HOME"','memos search q; pwd','memos search $(pwd)'])assert.equal(await hostShellHook('cursor-cli','preToolUse',{...input,tool_input:{command}},request),undefined);
 assert.equal((await hostShellCommand(['search','q'],{MEMOS_PM_TOOL_CALL:'{}'},request))?.status,'CONTEXT_MISSING');
 assert.equal((await hostShellCommand(['search','q'],{MEMOS_PM_TOOL_CALL:carrier,CODEX_THREAD_ID:'outer'},request))?.status,'CONTEXT_MISSING');
});

test('Cursor headless session IDs cannot authorize a user turn',async()=>{
 const requests:string[]=[];
 const decision:any=await hostShellHook('cursor-cli','preToolUse',{conversation_id:'same',generation_id:'same',tool_use_id:'c',tool_name:'Shell',tool_input:{command:'memos add x'}},async<T>(path:string)=>{requests.push(path);return {} as T;});
 assert.deepEqual(requests,[]);assert.match(decision.updated_input.command,/MEMOS_PM_TOOL_CALL/);
});

test('Grok uses the matching native tool_call metadata, never the most recent prompt',async t=>{
 const {grokToolTurn}=await import('../../src/adapters/grok-build/index.ts');
 const {mkdtemp,writeFile,rm}=await import('node:fs/promises');
 const base=await mkdtemp('/tmp/memos-grok-');t.after(()=>rm(base,{recursive:true,force:true}));
 const path=base+'/updates.jsonl',sessionId=base.split('/').at(-1)!;
 const row=(id:string,turn:string)=>JSON.stringify({method:'session/update',params:{sessionId,update:{sessionUpdate:'tool_call',toolCallId:id,title:'run_terminal_command'},_meta:{promptId:turn}}})+'\n';
 const raw={sessionId,transcriptPath:path,toolUseId:'call',toolName:'run_terminal_command',toolInput:{block_until_ms:30000,command:'memos add x'}};
 await writeFile(path,row('call','u')+row('other','new'));
 assert.equal(await grokToolTurn(raw),'u');
 assert.equal(await grokToolTurn({...raw,sessionId:'foreign'}),undefined);
 const requests:any[]=[];const decision:any=await hostShellHook('grok-build','pre_tool_use',{...raw,promptId:'u'},async<T>(_path:string,body:any)=>{requests.push(body);return {} as T;});
 assert.equal(requests[0].turnId,'u');assert.match(decision.hookSpecificOutput.updatedInput.command,/MEMOS_PM_TOOL_CALL/);
 await writeFile(path,row('call','u')+row('call','new'));assert.equal(await grokToolTurn(raw),undefined);
});

test('Antigravity admits only an identified run_command and never uses stepIdx as a turn',async()=>{
 const {hookEvents}=await import('../../src/adapters/_shared/hooks.ts');
 assert.ok(hookEvents['antigravity-cli']!.includes('PreToolUse'));
 const events:any[]=[];const request:Request=async<T>(_path:string,body:any)=>{events.push(body);return {} as T;};
 const input={conversationId:'s',stepIdx:19,toolCall:{name:'run_command',id:'c',args:{CommandLine:'memos search question',WaitMsBeforeAsync:5000}}};
 const missing:any=await hostShellHook('antigravity-cli','PreToolUse',input,request);
 assert.match(missing.overwrite.CommandLine,/MEMOS_PM_TOOL_CALL/);assert.equal(events.length,0);
 const scoped:any=await hostShellHook('antigravity-cli','PreToolUse',{...input,turn_id:'turn'},request);
 assert.deepEqual(Object.keys(scoped.overwrite),['CommandLine']);assert.equal(events[0].turnId,'turn');
 await hostShellHook('antigravity-cli','PreToolUse',{...input,turn_id:'turn',rootConversationId:'other'},request);
 assert.equal(events.length,1);
});

test('another host’s turn fields cannot authorize a shell call',async()=>{
 const attempted:string[]=[];
 const register:Request=async<T>(path:string)=>{attempted.push(path);return {} as T;};
 await hostShellHook('grok-build','PreToolUse',{sessionId:'s',generation_id:'foreign',prompt_id:'foreign',toolUseId:'c',toolName:'run_terminal_command',toolInput:{command:'memos search x'}},register);
 await hostShellHook('cursor-cli','preToolUse',{conversation_id:'s',promptId:'foreign',tool_use_id:'c',tool_name:'Shell',tool_input:{command:'memos search x'}},register);
 await hostShellHook('antigravity-cli','PreToolUse',{conversationId:'s',generation_id:'foreign',toolCall:{id:'c',name:'run_command',args:{CommandLine:'memos search x'}}},register);
 assert.deepEqual(attempted,[]);
});
