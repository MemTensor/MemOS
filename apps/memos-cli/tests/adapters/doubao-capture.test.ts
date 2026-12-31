import assert from 'node:assert/strict';
import { test, type TestContext } from 'node:test';
import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { serialize } from 'node:v8';
import { cacheWrite, checksum, varint } from '../helpers/doubao-project-cache.ts';
import { Store } from '../helpers/configured-service.ts';
import { captureDoubaoTurn, doubaoSessionsPath, doubaoChatCachePath } from '../../src/adapters/doubao-work/capture.ts';

async function fixture(t: TestContext) {
  const home = await mkdtemp(join(tmpdir(), 'doubao-capture-')), root = join(home, 'project');
  const store = new Store(':memory:');
  t.after(async () => { store.close(); await rm(home, { recursive: true, force: true }); });
  store.bindProject('project', root, 'test-space', 'http://localhost', 'doubao-work');
  const startedAt = Date.now() + 2000;
  const first = { sessionId: '100', answerId: '201', questionId: '200', root, startedAt };
  const second = { ...first, questionId: '300', answerId: '301', startedAt: startedAt + 5000 };
  const system = join(doubaoSessionsPath(home), first.sessionId, 'agents', 'm_test', 'system');
  await mkdir(system, { recursive: true });
  const section = (time: number, prompt: string) => '## [' + new Date(time).toISOString() + '] 需求\n' + prompt + '\n';
  await writeFile(join(system, 'assignment.md'), '# Assignment\n- Agent ID: m_test\n- Role: main\n- Assigned by: user\n\n' + section(startedAt, 'first request') + section(second.startedAt, 'second request'));
  const save = (rows: unknown[]) => writeFile(join(system, 'trajectory.jsonl'), rows.map(row => JSON.stringify(row)).join('\n') + '\n');
  return { home, store, first, second, save };
}
const call = { role: 'assistant', tool_calls: [{ id: 'shared', type: 'function', function: { name: 'Read', arguments: { file_path: '/skills/example/SKILL.md' } } }] };
const result = { role: 'tool', content: 'private skill body', tool_call_id: 'shared' };
const boundary = { role: 'user', content: '\n\nsecond request' };

function wal(messages: object[]) {
  return cacheWrite(Buffer.from([0, 1, 1, 1, 3, 1]), {messages});
}

test('caches a final reply only when all three IDs, completion state and complete tool results agree', async t => {
  const { home, store, first, save } = await fixture(t);
  const dir = doubaoChatCachePath(home);
  await mkdir(dir, { recursive: true });
  const reply = { conversation_id: first.sessionId, message_id: first.answerId, reply_id: first.questionId,
    ext: { finish_reason_chat: 'succeed:completion' },
    content_blocks_v2: [{ is_finish: true, content: { text_block: { text: 'cached final' } } }] };
  const other = { ...reply, reply_id: 'other', content_blocks_v2: [{ is_finish: true, content: { text_block: { text: 'wrong answer' } } }] };
  const path = join(dir, '000001.log');
  await save([call, result, boundary]);
  await writeFile(path, wal([other, { role: 'tool', content: reply }, { reasoning_content: reply }]));
  assert.equal(await captureDoubaoTurn(store, first, home), 'pending');
  const conflict = { ...reply, content_blocks_v2: other.content_blocks_v2 };
  await writeFile(path, wal([reply, conflict]));
  assert.equal(await captureDoubaoTurn(store, first, home), 'pending');
  const corrupt = wal([reply]); corrupt[0] ^= 1;
  await writeFile(path, corrupt);
  assert.equal(await captureDoubaoTurn(store, first, home), 'pending');
  await writeFile(path, wal([other, reply]));
  await save([call, boundary]);
  assert.equal(await captureDoubaoTurn(store, first, home), 'pending');
  await save([call, result, boundary]);
  assert.equal(await captureDoubaoTurn(store, first, home), 'complete');
  assert.equal(store.batches()[0]!.messages.at(-1)!.content, 'cached final');
});

// A single-entry restart block. Splitting the value into small literal runs makes
// the Snappy stream easy to verify by inspection.
function tableFile(message: object) {
  const snappy = (data: Buffer) => {
    const parts = [varint(data.length)];
    for (let i = 0; i < data.length; i += 40) {
      const run = data.subarray(i, i + 40);
      parts.push(Buffer.from([(run.length - 1) * 4]), run);
    }
    return Buffer.concat(parts);
  };
  const block = (key: Buffer, value: Buffer) => {
    const restarts = Buffer.alloc(8); restarts.writeUInt32LE(1, 4);
    const body = snappy(Buffer.concat([Buffer.from([0]), varint(key.length), varint(value.length), key, value, restarts]));
    const trailer = Buffer.alloc(5); trailer[0] = 1;
    trailer.writeUInt32LE(checksum(Buffer.concat([body, trailer.subarray(0, 1)])), 1);
    return Buffer.concat([body, trailer]);
  };
  const key = Buffer.concat([Buffer.from([0, 1, 1, 1, 3, 1]), Buffer.alloc(8)]);
  key.writeBigUInt64LE(257n, key.length - 8);
  const value = Buffer.concat([Buffer.from([1, 255, 17, 2]), snappy(serialize({ messages: [message] }))]);
  const data = block(key, value), index = block(key, Buffer.concat([Buffer.from([0]), varint(data.length - 5)]));
  const footer = Buffer.alloc(48);
  Buffer.concat([Buffer.from([0, 0]), varint(data.length), varint(index.length - 5)]).copy(footer);
  footer.writeBigUInt64LE(0xdb4775248b80fb57n, 40);
  return Buffer.concat([data, index, footer]);
}

test('recovers a correlated final from a compacted Snappy SSTable and compressed Blink value', async t => {
  const { home, store, first, save } = await fixture(t);
  const dir = doubaoChatCachePath(home);
  await mkdir(dir, { recursive: true });
  await save([call, result, boundary]);
  await writeFile(join(dir, '000002.ldb'), tableFile({ conversation_id: first.sessionId, message_id: first.answerId, reply_id: first.questionId,
    ext: { finish_reason_chat: 'succeed:completion' }, content_blocks_v2: [{ is_finish: true, content: { text_block: { text: 'compacted final' } } }] }));
  assert.equal(await captureDoubaoTurn(store, first, home), 'complete');
  assert.equal(store.batches()[0]!.messages.at(-1)!.content, 'compacted final');
});

test('desktop send time identifies one delayed heading and preserves the original message clocks', async t => {
  const {home,store,first,second,save}=await fixture(t);
  await save([call,result,{role:'assistant',content:'A'},boundary,{role:'assistant',content:'B'}]);
  const delayed={...first,startedAt:first.startedAt-1425,endedAt:first.startedAt+1300};
  assert.equal(await captureDoubaoTurn(store,delayed,home),'complete');
  assert.equal(await captureDoubaoTurn(store,delayed,home),'complete');
  const messages=store.batches()[0]!.messages;
  assert.deepEqual(messages.map(m=>m.content),['first request','','private skill body','A']);
  assert.deepEqual(messages.map(m=>m.chat_time),[new Date(delayed.startedAt).toISOString(),undefined,undefined,new Date(delayed.endedAt).toISOString()]);
  assert.equal(await captureDoubaoTurn(store,{...second,startedAt:second.startedAt-1200,endedAt:second.startedAt+800},home),'complete');
  assert.equal(store.batches().length,2);
  assert.equal(store.batches()[1]!.messages.at(-1)?.content,'B');
});

test('ambiguous or stale headings and incomplete tool pairs cannot move replies between turns', async t => {
  const {home,store,first,second,save}=await fixture(t);
  const start=first.startedAt-1200;
  await save([{role:'assistant',content:'A'},boundary,{role:'assistant',content:'B'}]);
  for(const endedAt of [start+900,second.startedAt+500])
    assert.equal(await captureDoubaoTurn(store,{...first,startedAt:start,endedAt},home),'pending');
  await save([call,boundary]);
  assert.equal(await captureDoubaoTurn(store,{...first,startedAt:start,endedAt:first.startedAt+500},home),'pending');
});

test('2.41 task snapshot can complete a missing journal final after task eviction, never after explicit deletion',async t=>{
  const {home,store,first,save}=await fixture(t);
  const dir=doubaoChatCachePath(home), key=Buffer.from([0,1,1,1,3,1]);
  await mkdir(dir,{recursive:true});
  await save([call,result,boundary]);
  const task=(status:number,reply_id=first.questionId)=>({state:{mainTaskDataMap:{task:{
    sentMessages:{[first.questionId]:{extra:{message_id:first.questionId,conversation_id:first.sessionId}}},
    receivedMessages:{[first.answerId]:{extra:{conversation_id:first.sessionId,message_id:first.answerId,reply_id,status,
      content_blocks_v2:[{is_finish:true,content:{text_block:{text:'recovered'}}}]}}}
  }}}});
  const turn={...first,endedAt:first.startedAt+2500};
  const read=async (a:unknown,b:unknown)=>{
    await writeFile(join(dir,'000001.log'),Buffer.concat([cacheWrite(key,a),cacheWrite(key,b,2n)]));
    return captureDoubaoTurn(store,turn,home);
  };
  const empty={state:{mainTaskDataMap:{}}};
  assert.equal(await read(task(4),undefined),'pending');
  assert.equal(await read(task(3),empty),'pending');
  assert.equal(await read(task(4,'wrong'),empty),'pending');
  assert.equal(await read(task(4),empty),'complete');
  assert.equal(store.batches()[0]?.messages.at(-1)?.content,'recovered');
});

test('Doubao ignores standalone reasoning between a call and its result without shifting native positions',async t=>{
  const {home,store,first,save}=await fixture(t);
  await save([call,{role:'assistant',reasoning_content:'PRIVATE_REASONING_MARKER'},result,
    {role:'assistant',content:'done',reasoning_content:'PRIVATE_REASONING_MARKER'},boundary]);
  assert.equal(await captureDoubaoTurn(store,first,home),'complete');
  assert.equal(await captureDoubaoTurn(store,first,home),'complete');
  const traces=store.rows('SELECT sourceId,raw,message FROM traces ORDER BY id');
  assert.deepEqual(traces.map(row=>row.sourceId),[0,1,3,4].map(i=>'doubao:200:'+i));
  assert.doesNotMatch(JSON.stringify([traces,store.batches()]),/PRIVATE_REASONING_MARKER/);
  assert.deepEqual(store.batches()[0]!.messages.map(m=>m.role),['user','assistant','tool','assistant']);
});

test('an unrelated duplicate heading cannot hide a uniquely matched later journal turn',async t=>{
  const {home,store,first,second,save}=await fixture(t);
  const assignment=join(doubaoSessionsPath(home),first.sessionId,'agents','m_test','system','assignment.md');
  const entry=(time:number,text:string)=>'## ['+new Date(time).toISOString()+'] 需求\n'+text+'\n';
  const write=(last:string)=>writeFile(assignment,'# Assignment\n- Role: main\n'+entry(first.startedAt,'old')+entry(first.startedAt,'old')+entry(second.startedAt,last));
  const answer={role:'assistant',content:'valid answer'};
  await write('second request');
  await save([{role:'assistant',content:'old answer'},{role:'user',content:'unrelated'},boundary,answer]);
  assert.equal(await captureDoubaoTurn(store,first,home),'pending');
  await save([boundary,answer,boundary,answer]);
  assert.equal(await captureDoubaoTurn(store,second,home),'pending');
  await writeFile(assignment,'# Assignment\n- Role: main\n'+entry(second.startedAt,'second request')+entry(first.startedAt,'old'));
  await save([boundary,answer]);
  assert.equal(await captureDoubaoTurn(store,second,home),'pending');
  await write('old');await save([{role:'user',content:'old'},answer]);
  assert.equal(await captureDoubaoTurn(store,second,home),'pending');
  await write('second request');await save([{role:'assistant',content:'old answer'},{role:'user',content:'unrelated'},boundary,answer]);
  assert.equal(await captureDoubaoTurn(store,{...second,endedAt:second.startedAt+200},home),'complete');
  assert.deepEqual(store.batches()[0]!.messages.map(m=>m.content),['second request','valid answer']);
});
