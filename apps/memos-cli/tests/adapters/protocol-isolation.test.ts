import {toolResultText} from '../../src/adapters/tool-result.ts';
import assert from 'node:assert/strict';
import test from 'node:test';
import {normalizeHook, processHook} from '../../src/adapters/_shared/hooks.ts';
import {normalizeTaskTrace} from '../../src/adapters/_shared/task-trace.ts';
import {userIdentity} from '../../src/adapters/_shared/user-identity.ts';

test('only Devin can consume DEVIN_PROJECT_DIR during startup and capture', async()=>{
  const env={DEVIN_PROJECT_DIR:'/devin'};
  const input={session_id:'s',hook_event_name:'SessionStart'};
  for(const agent of ['workbuddy','qwen-code','codebuddy-cli']){
    const seen:string[]=[];
    await processHook(agent,{...input,workspace_roots:['/project']},{env,request:async e=>{
      seen.push(e.cwd);
      return {sessionId:'s',conversationId:null,context:'',overview:''};
    }});
    assert.deepEqual(seen,['/project'],agent);
    await assert.rejects(normalizeHook(agent,input,{env}),/workspace path/);
  }
  assert.equal((await normalizeHook('devin-cli',input,{env})).cwd,'/devin');
  assert.equal((await normalizeHook('devin-cli',{...input,cwd:'/explicit'},{env})).cwd,'/explicit');
});

test('native envelopes are decoded only by the owning protocol',()=>{
  const trace=(agent:string,raw:unknown)=>normalizeTaskTrace(agent,{raw,sourceId:'s'})?.message;
  const kimi={type:'tool.result',toolCallId:'c',result:{output:'partial',isError:true}};
  const codex={type:'event_msg',payload:{type:'user_message',message:'question'}};
  const response={type:'response_item',payload:{type:'function_call_output',call_id:'c',output:'answer'}};
  const acp={method:'session/update',params:{update:{sessionUpdate:'user_message_chunk',content:{type:'text',text:'query'}}}};
  assert.equal(trace('kimi-code',kimi)?.isError,true);
  assert.equal(trace('kimi-code',kimi)?.content,'partial');
  assert.equal(trace('codex-cli',codex)?.content,'question');
  assert.equal(trace('codex-cli',response)?.tool_call_id,'c');
  assert.equal(trace('grok-build',acp)?.role,'user');
  for(const agent of ['qwen-code','factory-droid','zcode']){
    for(const raw of [kimi,codex,response,acp])assert.equal(trace(agent,raw),undefined,agent);
    assert.equal(trace(agent,{role:'user',content:'question'})?.content,'question');
  }
});

test('a message ID has no implicit Antigravity ownership',()=>{
  const row={role:'user',content:'question',id:'u'};
  assert.equal(userIdentity(row,'antigravity-cli')?.nativeTurnId,'antigravity:user:u');
  assert.equal(userIdentity(row,'qwen-code'),undefined);
  assert.equal(userIdentity(row,'qwenwork-cn'),undefined);
});

test('only Codex interprets native execution IDs and MCP envelopes',()=>{
  const raw={type:'event_msg',payload:{type:'item_completed',item:{type:'McpToolCall',id:'e'}}};
  const content=JSON.stringify({content:[{type:'text',text:'result'}]});
  const message={role:'tool',content,id:'e',tool_call_id:'e'};
  const trace={raw,sourceId:'row',message};
  assert.equal(normalizeTaskTrace('codex-cli',trace)?.message?.id,undefined);
  assert.equal(normalizeTaskTrace('qwen-code',trace)?.message?.id,'e');
  assert.equal(toolResultText('codex-cli',raw,'search',message),'result');
  assert.equal(toolResultText('qwen-code',raw,'search',message),undefined);
  assert.equal(toolResultText('codex-cli',{...raw,toolOutputKind:'string'},'search',message),undefined);
});

test('numeric turn IDs belong to Kimi and prompt IDs still work on all standard hooks',async()=>{
  const base={session_id:'s',cwd:'/project',hook_event_name:'UserPromptSubmit',turn_id:0,prompt_id:'p',prompt:'question'};
  const env={HOME:'/nonexistent'};
  assert.equal((await normalizeHook('kimi-code',base,{env})).nativeTurnId,'0');
  assert.equal((await normalizeHook('qwen-code',base,{env})).nativeTurnId,'p');
  assert.equal((await normalizeHook('kimi-code',{...base,turn_id:undefined},{env})).nativeTurnId,'p');
});

test('native hook boundary names cannot open or close another agent turn',async()=>{
  for(const name of ['beforeSubmitPrompt','userPromptTransformed','agentStop']){
    const event=await normalizeHook('qwen-code',{hook_event_name:name,session_id:'s',cwd:'/project',prompt:'q'});
    assert.equal(event.event,'trace-available');
    assert.ok(!event.records?.some(row=>row.message?.role==='user'));
  }
});

test('Codex nested message clock survives replay without making a Cline message',()=>{
  const nativeTime='2026-12-30T11:22:33.123Z';
  const row={sourceId:'nested-clock',raw:{type:'response_item',
    payload:{type:'message',role:'user',content:'host message',createdAt:nativeTime}}};
  const captured=normalizeTaskTrace('codex-cli',row)!;
  assert.equal(captured.message?.chat_time,nativeTime);
  assert.equal(normalizeTaskTrace('codex-cli',captured)?.message?.chat_time,nativeTime);
  assert.equal(normalizeTaskTrace('cline-cli',row),undefined);
});
