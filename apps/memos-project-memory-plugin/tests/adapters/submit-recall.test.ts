import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, rm, writeFile, appendFile } from 'node:fs/promises';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { processHook, hookEvents } from '../../src/adapters/_shared/hooks.ts';
import { PluginService, accountSpaces } from '../helpers/configured-service.ts';
import type { AgentEvent } from '../../src/adapters/types.ts';

const question = 'Which Space owns this request?';

// A directory in place of a JSONL file fails every attempt to read the body.
// These hosts supply all the submission evidence in the callback itself.
test('prompt-bearing hooks retrieve without opening parent or child transcripts', async t => {
  const root = await mkdtemp(join(tmpdir(), 'pm-hook-submit-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  for (const [agent, events] of Object.entries(hookEvents)) {
    const name = events.find(n => /^(UserPromptSubmit|beforeSubmitPrompt|userPromptTransformed)$/.test(n));
    if (!name || agent === 'grok-build') continue; // Explicit retrieval only.
    const seen: AgentEvent[] = [];
    const output = await processHook(agent, {
      hook_event_name: name, session_id:'s', sessionId:'s', conversation_id:'s', cwd:root,
      generation_id:'g', turn_id:'g', prompt:question, timestamp:Date.now(),
      ...(agent==='qwenwork-cn' ? { prompt_id:'s########0', submitted_prompt:question } : {}),
      transcript_path:root, transcriptPath:root, ...(agent==='qwenwork-cn' ? {} : { agent_id:'child', agent_transcript_path:root }),
    }, { request: async input => {
      seen.push(input);
      return {sessionId:'s',conversationId:'t',context:'MATCH',overview:''};
    } });
    assert.equal(seen.length, 1, agent);
    assert.equal(seen[0]?.event, 'turn-start', agent);
    assert.equal(seen[0]?.userInput, question, agent);
    assert.match(JSON.stringify(output), /MATCH/, agent);
  }
});

test('file-backed submissions send only the verified current user before replay',async t=>{
  const root=await mkdtemp(join(tmpdir(),'pm-native-submit-'));
  t.after(()=>rm(root,{recursive:true,force:true}));
  const path=join(root,'source.jsonl');
  await writeFile(path,['earlier question',question].map((content,index)=>JSON.stringify({
    type:'user',sessionId:'native',uuid:'user-'+index,promptId:'user-'+index,message:{role:'user',content}
  })).join('\n'));
  for (const agent of ['qwenwork-cn','antigravity-cli']) {
    const seen:AgentEvent[]=[];
    await processHook(agent,{session_id:'native',sessionId:'native',cwd:root,transcript_path:path,
      hook_event_name:agent==='antigravity-cli'?'PreInvocation':'UserPromptSubmit'},
      {request:async event=>{seen.push(event);return {sessionId:'s',conversationId:'t',context:'',overview:''};}});
    assert.equal(seen[0]?.userInput,question,agent);
    assert.deepEqual(seen[0]?.records?.map(row=>row.message?.content),[question],agent);
  }
});

for (const agent of ['claude-code','cursor-cli']) {
  test(agent+' returns recall while the previous capture is blocked', {timeout: 4000}, async t => {
    const root = await mkdtemp(join(tmpdir(),'pm-recall-independent-'));
    const service = new PluginService(join(root,'data'), {home:root,codexRoots:[]});
    t.after(async () => { await service.close(); await rm(root,{recursive:true,force:true}); });
    service.configure({apiKey:'fixture'});
    accountSpaces(service,'space');
    service.store.bindProject('test',root,'space',service.config.value.baseUrl,agent);
    let unblock!: () => void;
    const blocked = new Promise<void>(resolve => { unblock = resolve; });
    const reader = agent==='claude-code' ? service.claude : service.cursor;
    const collect = t.mock.method(reader as unknown as {collect():Promise<void>},'collect',()=>blocked);
    const prior = reader.flush();
    await new Promise<void>(resolve=>setImmediate(resolve));
    assert.equal(collect.mock.callCount(),1);
    service.cloud.call = async <T>(path:string,body:any) => {
      assert.equal(path,'search/memory');
      assert.equal(body.query,question);
      assert.deepEqual(body.space_ids,['space']);
      return {content:'MATCH'} as T;
    };
    try {
      const result=await processHook(agent,{
        session_id:'s',conversation_id:'s',cwd:root,generation_id:'g',prompt_id:'g',
        hook_event_name:agent==='claude-code'?'UserPromptSubmit':'beforeSubmitPrompt',
        prompt:question,transcript_path:join(root,'missing.jsonl')
      },{ request:event=>service.event(event) });
      assert.match(JSON.stringify(result),/MATCH/);
      assert.equal(collect.mock.callCount(),1);
      const table=agent==='claude-code'?'claude_receipts':'cursor_receipts';
      assert.equal(service.store.rows('SELECT id FROM '+table).length,1);
    } finally { unblock(); await prior; }
  });
}

test('later callbacks still capture prior rounds and the current answer after a fast submit', async t => {
  const root=await mkdtemp(join(tmpdir(),'pm-recall-trace-'));
  t.after(()=>rm(root,{recursive:true,force:true}));
  const path=join(root,'trace.jsonl');
  const row=(role:string,content:string)=>JSON.stringify({role,content})+'\n';
  await writeFile(path,row('user','earlier')+row('assistant','earlier response'));
  const received:AgentEvent[]=[];
  const send=(hook_event_name:string)=>processHook('qwen-code',{session_id:'s',cwd:root,hook_event_name,transcript_path:path,prompt:question,turn_id:'g'},
    {request: async event=>{received.push(event);return {sessionId:'s',conversationId:'t',context:'',overview:''};}});
  await send('UserPromptSubmit');
  assert.deepEqual(received[0]?.records?.map(r=>r.message?.content),[question]);
  await appendFile(path,row('user',question)+row('assistant','reply'));
  await send('Stop');
  assert.ok(received[1]?.records?.some(r=>r.message?.content==='earlier response'));
  assert.ok(received[1]?.records?.some(r=>r.message?.content==='reply'));
  assert.equal(received[1]?.userInput,undefined);
});

test('WorkBuddy recovers prior native tasks on the background tick without changing the active turn', async t => {
  const home = await mkdtemp(join(tmpdir(),'pm-submit-workbuddy-'));
  const service = new PluginService(join(home,'data'), {home,codexRoots:[]});
  t.after(async () => { await service.close(); await rm(home,{recursive:true,force:true}); });
  service.store.bindProject('P',home,'space',service.config.value.baseUrl,'workbuddy');
  const path=join(home,'s.jsonl'), timestamp=Date.now();
  const user={sessionId:'s',cwd:home,type:'message',providerData:{conversationRequestId:'one',startsNewUserRequest:true},timestamp,id:'q',role:'user',content:'earlier'};
  const answer={...user,id:'a',role:'assistant',content:'answer',status:'completed'};
  await writeFile(path,[user,answer,{type:'acp-terminal-state',sessionId:'s',requestId:'one',parentId:'a',stopReason:'end_turn',timestamp}].map(row=>JSON.stringify(row)+'\n').join(''));
  const input={session_id:'s',cwd:home,generation_id:'two',transcript_path:path,hook_event_name:'UserPromptSubmit',prompt:question};
  await processHook('workbuddy',input,{request:event=>service.event(event)});
  const ids=()=>service.store.rows('SELECT message FROM traces ORDER BY id').map(r=>JSON.parse(String(r.message)).id);
  assert.deepEqual(ids(),[]);
  await service.history.flushWorkBuddy();
  assert.deepEqual(ids(),['q','a']);
  assert.equal(service.store.row('SELECT nativeKey FROM turns WHERE id=(SELECT currentTurnId FROM sessions WHERE nativeSessionId=?)','s')?.nativeKey,'two');
});

test('Copilot accepts the host invocation ID before its journal is available', async () => {
  const events: AgentEvent[] = [];
  await processHook('copilot-cli', {
    sessionId:'native',cwd:'/project',hook_event_name:'userPromptTransformed',
    prompt:question,timestamp:1,hookInvocationId:'host-submit',transcriptPath:'/unavailable/session.jsonl',
  }, { request: async event => {
    events.push(event);
    return {sessionId:'session',conversationId:'turn',context:'MATCH',overview:''};
  } });
  assert.equal(events[0]?.turnKey,'userPromptTransformed:invocation:host-submit');
  assert.equal(events[0]?.userInput,question);
});

test('Kimi with an explicit turn ID does not need the wire reader to authorize recall',async t=>{
  const home=await mkdtemp(join(tmpdir(),'pm-kimi-submit-'));
  t.after(()=>rm(home,{recursive:true,force:true}));
  await writeFile(join(home,'session_index.jsonl'),'invalid capture index');
  const events:AgentEvent[]=[];
  await processHook('kimi-code',{session_id:'s',cwd:home,hook_event_name:'UserPromptSubmit',turn_id:0,prompt:question},
    {env:{KIMI_CODE_HOME:home}, request:async event=>{
      events.push(event);return {sessionId:'session',conversationId:'turn',context:'MATCH',overview:''};
    }});
  assert.equal(events[0]?.nativeTurnId,'0');
  assert.equal(events[0]?.userInput,question);
});
