import assert from 'node:assert/strict';
import test from 'node:test';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { hookEvents, normalizeHook } from '../../src/adapters/_shared/hooks.ts';
import { WorkBuddyTranscript } from '../../src/adapters/workbuddy/turn.ts';
import { captureTurn } from '../../src/storage/turn-capture.ts';
import { Store, configureAgent } from '../helpers/configured-service.ts';
import { recoverCaptures, stageCapture } from '../../src/adapters/_shared/capture-inbox.ts';

async function fixture(t: test.TestContext) {
  const cwd = await mkdtemp(join(tmpdir(),'workbuddy-cli-'));
  const transcript_path = join(cwd,'s.jsonl'), store = new Store(':memory:');
  t.after(async()=>{store.close();await rm(cwd,{recursive:true,force:true});});
  store.bindProject('P',cwd,'space','http://fixture','workbuddy');
  const session = {session_id:'s',cwd,transcript_path,generation_id:'t',client:'CLI'};
  const hook = async (hook_event_name:string, extra:object={}) => {
    const event = await normalizeHook('workbuddy',{...session,hook_event_name,...extra});
    captureTurn(store,event,true);
    store.preparePendingUploads();
  };
  const submit = {prompt:'question',is_internal_continuation:false};
  const final = {agent_type:'cli',final_stop_reason:'completed',is_truncation_recovery:false};
  const row = {type:'message',sessionId:'s',cwd,providerData:{conversationRequestId:'t'}};
  const now = Date.now()+10;
  const user = {...row,id:'u',role:'user',timestamp:now,content:[{type:'input_text',text:'question'}]};
  const answer = {...row,id:'a',parentId:'u',role:'assistant',status:'completed',timestamp:now+1,
    content:[{type:'output_text',text:'answer'}],message:{usage:{}}};
  const write = (...rows:object[])=>writeFile(transcript_path,rows.map(r=>JSON.stringify(r)).join('\n')+'\n');
  const batches = ()=>store.rows('SELECT messages FROM batches').map(r=>JSON.parse(String(r.messages)));
  return {store,session,hook,submit,final,user,answer,write,batches,transcript_path};
}

test('WorkBuddy CLI FinalStop closes the submitted generation once with the original clocks',async t=>{
  const f = await fixture(t);
  await f.hook('UserPromptSubmit',f.submit);
  await f.write(f.user,{type:'file-history-snapshot'},{type:'session-meta',sessionId:'s'},f.answer);
  await f.hook('Stop',{stop_reason:'completed',agent_type:'cli',last_assistant_message:'answer'});
  assert.deepEqual(f.batches(),[]);
  await f.hook('FinalStop',f.final);
  await f.hook('FinalStop',f.final);
  assert.deepEqual(f.batches(),[[
    {id:'u',role:'user',content:'question',chat_time:new Date(f.user.timestamp).toISOString()},
    {id:'a',role:'assistant',content:'answer',chat_time:new Date(f.answer.timestamp).toISOString()},
  ]]);
  assert.equal(f.store.rows('SELECT id FROM traces').length,2);
  assert.ok(hookEvents.workbuddy.includes('FinalStop'));
  const history = new WorkBuddyTranscript('s');
  for (const raw of [f.user,f.answer]) history.add({sourceId:raw.id,raw});
  assert.deepEqual([...history.turns()],[]);
});

test('WorkBuddy CLI refuses a missing submit or an internal continuation',async t=>{
  const f = await fixture(t);
  await f.write(f.user,f.answer);
  await f.hook('FinalStop',f.final);
  await f.hook('UserPromptSubmit',{...f.submit,is_internal_continuation:true});
  await f.hook('Stop',{stop_reason:'completed',agent_type:'cli'});
  await f.hook('FinalStop',f.final);
  assert.deepEqual(f.store.rows('SELECT id FROM turns'),[]);
  assert.deepEqual(f.batches(),[]);
});

test('WorkBuddy CLI cannot override ACP or complete another request, an incomplete chain',async t=>{
  const f = await fixture(t);
  await f.hook('UserPromptSubmit',f.submit);
  await f.write(f.user,f.answer);
  for (const extra of [{client:'desktop'},{agent_type:'child'},{generation_id:'other'},{final_stop_reason:'unrecognized'},{is_truncation_recovery:true}]) {
    await f.hook('FinalStop',{...f.final,...extra});
  }
  for (const rows of [
    [{...f.user,providerData:{...f.user.providerData,startsNewUserRequest:true}},f.answer],
    [{...f.user,providerData:{...f.user.providerData,startsNewUserRequest:false}},f.answer],
    [f.user,{...f.answer,parentId:'foreign'}],
    [f.user,{...f.answer,cwd:f.user.cwd+'/other'}],
    [f.user,{...f.answer,sessionId:'different'}],
    [f.user,{...f.answer,status:'incomplete'}],
    [f.user,{type:'function_call',name:'Read',id:'c',callId:'orphan',arguments:'{}',parentId:'u',
      sessionId:'s',cwd:f.user.cwd,providerData:f.user.providerData,timestamp:f.answer.timestamp}, {...f.answer,parentId:'c'}],
    [f.user,{...f.answer,timestamp:undefined}],
    [f.user,{...f.user,id:'u2'},f.answer],
    [f.user,f.answer,{type:'acp-terminal-state',sessionId:'s',requestId:'t',stopReason:'error',parentId:'a'}],
  ]) {
    await f.write(...rows);
    await f.hook('FinalStop',f.final);
  }
  assert.deepEqual(f.batches(),[]);
});

const state = (store:Store) => store.row(
  'SELECT t.completedAt,l.outcome FROM turns t JOIN local_turn_state l ON l.conversationId=t.id WHERE t.nativeKey=turn_key(?)','t');

for (const reason of ['failed','cancelled','interrupted']) {
  test(`WorkBuddy CLI FinalStop closes a submitted ${reason} turn without uploading it`,async t=>{
    const f = await fixture(t);
    await f.hook('UserPromptSubmit',f.submit);
    if (reason!=='failed') await f.write(f.user,{...f.answer,status:'incomplete'});
    await f.hook('Stop',{agent_type:'cli',stop_reason:reason});
    assert.equal(state(f.store)?.completedAt,null);
    const stop = {...f.final,final_stop_reason:reason};
    await f.hook('FinalStop',{...stop,generation_id:'other'});
    assert.equal(state(f.store)?.completedAt,null);
    await f.hook('FinalStop',stop);
    assert.equal(state(f.store)?.outcome,reason);
    assert.ok(state(f.store)?.completedAt);
    assert.equal(f.store.rows('SELECT id FROM traces').length,reason==='failed' ? 0 : 2);
    await f.write(f.user,f.answer);
    await f.hook('FinalStop',f.final);
    assert.equal(state(f.store)?.outcome,reason);
    assert.deepEqual(f.batches(),[]);
  });
}

test('WorkBuddy CLI ignores a broken earlier row and a trailing cwd separator, never a gap within this request',async t=>{
  const f = await fixture(t);
  await f.hook('UserPromptSubmit',f.submit);
  const rows = [f.user,f.answer].map(r=>JSON.stringify({...r,cwd:r.cwd+'/'}));
  await writeFile(f.transcript_path,rows.join('\n{bad\n')+'\n');
  await f.hook('FinalStop',f.final);
  assert.equal(state(f.store)?.completedAt,null);
  await writeFile(f.transcript_path,'{bad\n'+rows.join('\n')+'\n');
  await f.hook('FinalStop',f.final);
  assert.equal(f.batches().length,1);
});

test('WorkBuddy CLI Stop cannot close an earlier ACP-shaped snapshot or a continuing generation',async t=>{
  const f = await fixture(t);
  await f.hook('UserPromptSubmit',f.submit);
  await f.write({...f.user,providerData:{...f.user.providerData,startsNewUserRequest:true}},f.answer,
    {type:'acp-terminal-state',sessionId:'s',requestId:'t',stopReason:'end_turn',parentId:'a',timestamp:f.answer.timestamp+1});
  await f.hook('Stop',{agent_type:'cli',stop_reason:'completed'});
  assert.equal(state(f.store)?.completedAt,null);
  assert.deepEqual(f.batches(),[]);
});

test('WorkBuddy CLI preserves the FinalStop outcome across inbox recovery',async t=>{
  const f = await fixture(t);
  const {cwd} = f.session;
  configureAgent(cwd,'workbuddy');
  await f.hook('UserPromptSubmit',f.submit);
  const event = await normalizeHook('workbuddy',{...f.session,...f.final,hook_event_name:'FinalStop',final_stop_reason:'failed'});
  await stageCapture(event,cwd,cwd);
  await recoverCaptures(cwd,cwd,async e=>!!captureTurn(f.store,e,false),e=>{throw e;},Date.now()+60000);
  assert.ok(state(f.store)?.completedAt);
  assert.equal(state(f.store)?.outcome,'failed');
  assert.deepEqual(f.batches(),[]);
});
