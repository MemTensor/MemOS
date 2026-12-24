import { KimiTranscript } from '../../src/adapters/kimi-code/turn.ts';
import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, mkdir, writeFile, rm } from 'node:fs/promises';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { HistoryService } from '../../src/server/history.ts';
import { Store } from '../helpers/configured-service.ts';

const start = Date.parse('2026-12-10T01:00:00Z');
const stamp = (n: number) => new Date(start + n).toISOString();
const row = (type: string, offset: number, data: object) => ({type, agentId: 'main', time: start + offset, ...data});
const loop = (at: number, event: object) => row('context.append_loop_event', at, {event});
const prompt = (turnId: number, id = 'p' + turnId) => [
  row('turn.prompt', turnId * 10, {turnId, promptId: 'p' + turnId, origin: {kind:'user'}}),
  row('context.append_message', turnId * 10 + 1, {message:{role:'user', id, content:'question', origin:{kind:'user'}}}),
];
const answer = (turnId: number) => loop(turnId * 10 + 7, {type:'content.part', turnId:String(turnId), part:{type:'text',text:'answer'}});
const ended = (turnId: number, reason = 'completed') => row('turn.ended', turnId * 10 + 8, {turnId,reason});
const call = {type:'tool.call',turnId:'0',uuid:'tool-uuid',name:'Read',args:{path:'file'},toolCallId:'call'};
const result = {type:'tool.result',toolCallId:'call',parentUuid:'tool-uuid',result:{output:'hello'}};

test('Kimi history uses the native user turn, exact message clocks and matching completion, including turn zero', async t => {
  const home = await mkdtemp(join(tmpdir(),'pm-kimi-history-')), sessionDir=join(home,'.kimi-code/sessions/work/session');
  const store = new Store(':memory:'), history = new HistoryService(store,{home});
  t.after(async()=>{history.close();store.close();await rm(home,{recursive:true,force:true});});
  const {scopeId}=store.bindProject('P','/project','s','http://fixture','kimi-code');
  await mkdir(join(sessionDir,'agents/main'),{recursive:true});
  await writeFile(join(home,'.kimi-code/session_index.jsonl'),JSON.stringify({sessionId:'session',sessionDir,workDir:'/project'}));
  const rows = [
    ...prompt(0), row('context.append_message',2,{message:{role:'user',content:'internal',origin:{kind:'injection'}}}),
    loop(3,call), loop(4,result), answer(0), ended(0),
    ...prompt(1), answer(1), ended(1,'failed'),
    ...prompt(2,'foreign'), answer(2), ended(2),
    ...prompt(3), answer(3), ended(3,'cancelled'),
    ...prompt(4), answer(4), ended(4,'blocked'),
    ...prompt(5), answer(5), ended(5),
    ...prompt(6), answer(6), ended(6),
  ];
  await writeFile(join(sessionDir,'agents/main/wire.jsonl'),rows.map(r=>JSON.stringify(r)).join('\n'));
  const cutoff=stamp(67), selected=await history.selectTurns(scopeId,stamp(0),cutoff,100);
  assert.deepEqual(selected.turns.map(t=>[t.turnKey,t.completedAt]),[['0',stamp(8)],['5',stamp(58)]]);
  const loaded=await history.materializeSelected(scopeId,selected.turns,cutoff);
  assert.equal(loaded.skipped,0);
  const messages=store.rows('SELECT message FROM traces ORDER BY id').map(r=>JSON.parse(String(r.message)));
  assert.deepEqual(messages.map(m=>m.role),['user','assistant','tool','assistant','user','assistant']);
  assert.deepEqual(messages.map(m=>m.chat_time),[1,3,4,7,51,57].map(stamp));
  assert.equal(messages[2].content,'hello');
});


test('Kimi native clock skips queued cancellations and only exposes live main-agent calls owned by a verified user', () => {
  const reader=new KimiTranscript();
  let index=0;
  const add=(...rows:object[])=>rows.forEach(raw=>reader.add({raw,sourceId:'source-'+index++}));
  assert.equal(reader.nextTurnId,'0');
  add(prompt(0)[0]);
  assert.equal(reader.activeKey,undefined);
  add(prompt(0)[1],row('turn.cancel',2,{turnId:1,target:'queued'}),loop(3,call));
  assert.equal(reader.nextTurnId,'2');
  assert.equal(reader.activeKey,'0');
  assert.deepEqual(reader.pendingCall('call'),call);
  add(loop(4,result));
  assert.equal(reader.pendingCall('call'),undefined);
  add(answer(0),ended(0),...prompt(2,'wrong'));
  assert.equal(reader.activeKey,undefined);
  add(...prompt(3),{...loop(32,{...call,turnId:'3'}),agentId:'subagent'});
  assert.equal(reader.activeKey,'3');
  assert.equal(reader.pendingCall('call'),undefined);
  add(row('turn.cancel',33,{turnId:3,target:'active'}));
  assert.equal(reader.activeKey,undefined);
  add(loop(40,{type:'step.begin',turnId:'7'}),loop(41,{...result,turnId:'99'}));
  assert.equal(reader.nextTurnId,'8');
  add(ended(10));
  assert.equal(reader.nextTurnId,'11');
  assert.deepEqual([...reader.turns()][0]?.records.map(r=>r.nativeTurnId),['0','0','0','0']);
});

test('Kimi no longer authorizes a prior call after conflicting evidence or an unobserved newer turn', () => {
  for (const conflicting of [
    loop(4,{...call,uuid:'another-call'}),
    loop(4,{...result,parentUuid:'wrong-call'}),
    loop(4,{type:'step.begin',turnId:'1'}),
    ended(1),
  ]) {
    const reader = new KimiTranscript();
    [...prompt(0),loop(3,call),conflicting].forEach((raw,i)=>reader.add({raw,sourceId:'row-'+i}));
    assert.equal(reader.pendingCall('call'),undefined);
  }
});
