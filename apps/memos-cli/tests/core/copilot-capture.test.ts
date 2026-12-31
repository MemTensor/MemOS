import { cloudMessages } from '../../src/cloud/message-ids.ts';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, writeFile, appendFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { PluginService } from '../helpers/configured-service.ts';
import { copilotEvent } from '../../src/adapters/copilot-cli/capture.ts';
import { processHook } from '../../src/adapters/_shared/hooks.ts';
import { captureUploads } from '../helpers/capture-uploads.ts';

async function fixture(t: { after(fn: () => Promise<void>): void }) {
  const dir = await mkdtemp(join(tmpdir(), 'pm-copilot-'));
  const { uploads, call } = captureUploads();
  let service = new PluginService(join(dir, 'data'), { home: dir, codexRoots: [] });
  t.after(async () => { service.close(); await rm(dir, { recursive: true, force: true }); });
  service.cloud.call = call;
  service.configure({ authMode: 'none' });
  service.store.bindProject('project', dir, 'space', service.config.value.baseUrl, 'copilot-cli');
  const rows: Record<string, unknown>[] = [], path = join(dir, 'events.jsonl');
  let time = Date.now() + 10, id = 0, previous: string | null = null;
  const add = (type: string, data: unknown) => {
    const eventId = `event-${++id}`;
    rows.push({ type, data, id: eventId, parentId: previous, timestamp: new Date(++time).toISOString() });
    previous = eventId;
  };
  add('session.start', { sessionId: 'native', context: { cwd: dir } });
  const save = () => writeFile(path, rows.map(row => JSON.stringify(row)).join('\n') + '\n');
  const request = Object.assign((event: import('../../src/adapters/types.ts').AgentEvent) => service.event(event), {
    activation: async () => true,
    createContext: (identity: Parameters<PluginService['createContext']>[0]) => service.createContext(identity),
  });
  const hook = async (name: string, input: Record<string, unknown>) => { const result = await processHook('copilot-cli', { sessionId: 'native', cwd: dir, transcriptPath: path, ...input }, { event: name, request }); await service.copilot.flush(); return result; };
  async function prompt(label: string, content = 'hello', submittedAt?: number) {
    const input = { sessionId: 'native', cwd: dir, timestamp: submittedAt ?? ++time, prompt: content, transformedPrompt: `HOST ${content}` };
    add('hook.start', { hookType: 'userPromptTransformed', hookInvocationId: label, input });
    await save();
    const output = await hook('userPromptTransformed', input);
    add('hook.end', { hookType: 'userPromptTransformed', hookInvocationId: label, success: true, output });
    add('session.info', { infoType: 'host', message: 'native metadata between the hook and the user' });
    const transformed = (output as { modifiedTransformedPrompt?: string }).modifiedTransformedPrompt ?? input.transformedPrompt;
    add('user.message', { content, transformedContent: transformed, messageId: label, interactionId: label, turnId: label });
    add('system.message', { role: 'system', content: 'HOST SECRET' });
    await save(); return label;
  }
  function answer(label: string, content = '你好。有什么可以帮你？') {
    add('assistant.turn_start', { turnId: label, interactionId: label });
    add('assistant.message', { content, messageId: `answer-${label}`, originatingMessageId: label, interactionId: label, turnId: label, toolRequests: [] });
    add('assistant.turn_end', { turnId: label });
  }
  async function stop() {
    const input = { sessionId: 'native', cwd: dir, timestamp: ++time, transcriptPath: path, stopReason: 'end_turn' };
    const invocation = `stop-${id}`;
    add('hook.start', { hookType: 'agentStop', hookInvocationId: invocation, input });
    add('hook.end', { hookType: 'agentStop', hookInvocationId: invocation, success: true });
    await save(); return input;
  }
  const replay = (raw: Awaited<ReturnType<typeof stop>>) => copilotEvent({
    agentType: 'copilot-cli', nativeSessionId: 'native', cwd: dir, event: 'trace-available', raw,
  }, 'agentStop', {});
  return { replay, get service() { return service; }, restart() { service.close(); service = new PluginService(join(dir, 'data'), { home: dir, codexRoots: [] }); service.cloud.call = call; }, rows, add, save, path, hook, prompt, answer, stop, uploads };
}

test('Copilot tool cycles remain in one user round with complete tool results without reasoning', async t => {
  const f = await fixture(t); await f.prompt('one');
  f.add('assistant.turn_start', { turnId: '0' });
  f.add('assistant.message', { messageId: 'call-message', originatingMessageId: 'one', turnId: '0', content: 'checking', reasoningText: 'readable thought', reasoningOpaque: 'not-readable', toolRequests: [{ toolCallId: 'call', name: 'bash', arguments: { command: 'pwd' } }] });
  f.add('tool.execution_start', { toolCallId: 'call', toolName: 'bash', arguments: { command: 'pwd' }, turnId: '0' });
  const result = { content: 'short', detailedContent: 'full result', structuredContent: { directory: '/project' } };
  f.add('tool.execution_complete', { toolCallId: 'call', success: true, result });
  f.add('assistant.turn_end', { turnId: '0' });
  f.answer('one', 'done');
  const stop = await f.stop(), replay = await f.replay(stop);
  for (const record of replay.records ?? []) assert.equal(record.message?.chat_time, (record.raw as { timestamp: string }).timestamp);
  await f.hook('agentStop', stop); await f.service.sync();
  assert.deepEqual(f.uploads[0]?.space_ids, ['space']);
  const messages = f.uploads[0]!.messages;
  assert.deepEqual(messages.map((m: { role: string }) => m.role), ['user', 'assistant', 'tool', 'assistant']);
  assert.deepEqual(messages.map(message => message.chat_time), replay.records?.map(record => (record.raw as { timestamp: string }).timestamp));
  assert.equal(messages.filter((m: { tool_calls?: unknown[] }) => m.tool_calls?.length).length, 1);
  assert.deepEqual(JSON.parse(String(messages[2]!.content)), result);
  assert.doesNotMatch(JSON.stringify([messages,f.service.store.rows('SELECT raw,message FROM traces')]), /readable thought|not-readable/);
  assert.equal(new Set(messages.map(message => message.id)).size, messages.length);
  const frozen = JSON.stringify(f.service.store.batches()[0]!.messages);
  assert.deepEqual(cloudMessages(JSON.parse(frozen)), messages);
  f.restart(); await f.service.sync();
  assert.equal(JSON.stringify(f.service.store.batches()[0]!.messages), frozen);
  assert.equal(f.service.store.rows('SELECT * FROM turns').length, 1);
});

test('Copilot reconciles a stale origin against the current interaction and restores native message times', async t => {
  const f = await fixture(t);
  await f.prompt('first'); f.answer('first'); await f.hook('agentStop', await f.stop());
  await f.prompt('second', 'list spaces');
  const native = f.rows.findLast(row => row.type === 'user.message')!;
  f.add('assistant.turn_start', { turnId: '0', interactionId: 'second' });
  f.add('assistant.message', { content: '', originatingMessageId: 'first', interactionId: 'second', turnId: '0',
    toolRequests: [{ toolCallId: 'list', name: 'memos', arguments: { args: ['space', 'list'] } }] });
  f.add('tool.execution_complete', { toolCallId: 'list', interactionId: 'second', result: { content: 'result' } });
  f.add('assistant.turn_end', { turnId: '0' });
  f.add('assistant.message', { content: 'done', originatingMessageId: 'first', interactionId: 'second' });
  const stop = await f.stop();
  const replay = await f.replay(stop);
  assert.equal(replay.turnKey, 'userPromptTransformed:invocation:second');
  assert.deepEqual(replay.records?.map(r => r.message?.role), ['user', 'assistant', 'tool', 'assistant']);
  await f.hook('agentStop', stop);
  assert.equal(f.service.store.rows('SELECT * FROM copilot_receipts').length, 0);
  const saved = f.service.store.rows('SELECT message FROM traces ORDER BY id').map(r => JSON.parse(String(r.message)));
  assert.equal(saved.filter(m => m.role === 'user').length, 2);
  assert.equal(saved.find(m => m.id === 'second')?.chat_time, native.timestamp);
  assert.deepEqual(saved.slice(-4).map(m => m.chat_time), replay.records?.map(r => (r.raw as { timestamp: string }).timestamp));
  const answer = f.rows.findLast(row => row.type === 'assistant.message')!;
  answer.data = { ...(answer.data as object), interactionId: 'first' };
  await f.save();
  await assert.rejects(f.replay(stop), /用户消息归属不匹配/);
});

test('Copilot uses native invocations for same-millisecond submissions and keeps pre-submit identity aligned with replay', async t => {
  const f = await fixture(t), timestamp = Date.now() + 100;
  await f.prompt('one', 'same question', timestamp); f.answer('one', 'first answer');
  const first = await f.stop(); await f.hook('agentStop', first);
  await f.prompt('two', 'same question', timestamp); f.answer('two', 'second answer');
  const second = await f.stop(); await f.hook('agentStop', second); await f.service.sync();
  const turns = f.service.store.rows('SELECT id,nativeKey FROM turns ORDER BY rowid');
  assert.equal(turns.length, 2);
  assert.notEqual(turns[0]!.nativeKey, turns[1]!.nativeKey);
  const contexts = f.service.store.rows('SELECT nativeTurnId FROM create_contexts ORDER BY rowid');
  assert.deepEqual(contexts.map(row => row.nativeTurnId), ['userPromptTransformed:invocation:one', 'userPromptTransformed:invocation:two']);
  assert.deepEqual(f.uploads.flatMap(upload => upload.messages).filter(message => message.role === 'user').map(message => message.id), ['one', 'two']);
});

test('Copilot refuses ambiguous open native submissions and never invents an identity without a source', async t => {
  const f = await fixture(t), timestamp = Date.now() + 100;
  const input = { sessionId: 'native', cwd: f.service.store.row('SELECT root FROM projects')!.root, timestamp, prompt: 'same question' };
  for (const hookInvocationId of ['one', 'two']) f.add('hook.start', { hookType: 'userPromptTransformed', hookInvocationId, input });
  await f.save();
  await assert.rejects(f.hook('userPromptTransformed', input), /唯一|不明确|对应/);
  await assert.rejects(copilotEvent({ agentType: 'copilot-cli', nativeSessionId: 'native', cwd: String(input.cwd), event: 'turn-start',
    raw: { ...input, transcriptPath: f.path + '.missing' } }, 'userPromptTransformed', {}), /ENOENT|来源/);
  assert.equal(f.service.store.rows('SELECT * FROM turns').length, 0);
  assert.equal(f.service.store.rows('SELECT * FROM create_contexts').length, 0);
});

test('Copilot waits for its exact native hook record to reach disk before reserving identity', async t => {
  const f = await fixture(t), cwd = String(f.service.store.row('SELECT root FROM projects')!.root);
  const input = { sessionId: 'native', cwd, timestamp: Date.now(), prompt: 'delayed native source' };
  const path = f.path + '.delayed';
  const rows = [...f.rows, { id: 'delayed-submit', parentId: f.rows.at(-1)!.id, type: 'hook.start',
    timestamp: new Date(input.timestamp).toISOString(), data: { hookType: 'userPromptTransformed', hookInvocationId: 'native-delayed', input } }];
  const append = (async () => { await delay(100); await writeFile(path, rows.map(row => JSON.stringify(row)).join('\n') + '\n'); })();
  const result = await copilotEvent({ agentType: 'copilot-cli', nativeSessionId: 'native', cwd, event: 'turn-start', raw: { ...input, transcriptPath: path } }, 'userPromptTransformed', {});
  await append;
  assert.equal(result.turnKey, 'userPromptTransformed:invocation:native-delayed');
});

test('Copilot upgrades an unambiguous legacy timestamp turn without creating another local conversation', async t => {
  const f = await fixture(t), timestamp = Date.now() + 100;
  await f.prompt('legacy-native', 'old installed submission', timestamp);
  const local = f.service.store.row('SELECT id FROM sessions')!;
  const turn = f.service.store.row('SELECT id FROM turns')!;
  const key = `userPromptTransformed:${timestamp}`, source = `hook:native:${key}`;
  f.service.store.db.prepare('UPDATE turns SET nativeKey=turn_key(?) WHERE id=?').run(key, String(turn.id));
  f.service.store.db.prepare('UPDATE traces SET sourceId=source_key(?) WHERE sessionId=? AND conversationId=?').run(source, String(local.id), String(turn.id));
  f.service.store.db.prepare('UPDATE create_contexts SET nativeTurnId=?').run(key);
  f.answer('legacy-native', 'native final answer');
  const stop = await f.stop(); await f.hook('agentStop', stop); await f.service.sync();
  assert.equal(f.service.store.rows('SELECT * FROM turns').length, 1);
  assert.ok(f.service.store.row('SELECT completedAt FROM turns WHERE id=?', String(turn.id))?.completedAt);
  assert.equal(f.uploads.length, 1);
  assert.deepEqual(f.uploads[0]!.messages.map(message => message.role), ['user', 'assistant']);
  assert.equal(f.uploads[0]!.messages[0]!.id, 'legacy-native');
  assert.equal(f.service.store.rows('SELECT * FROM copilot_receipts').length, 0);
});

test('Copilot replays its exact completed invocation while a later native record is only partially written', async t => {
  const f = await fixture(t);
  await f.prompt('one'); f.answer('one', 'completed answer');
  const stop = await f.stop();
  await appendFile(f.path, '{"id":"later-partial');
  const replay = await f.replay(stop);
  assert.equal(replay.turnKey, 'userPromptTransformed:invocation:one');
  assert.deepEqual(replay.records?.map(record => record.message?.content), ['hello', 'completed answer']);
  await f.hook('agentStop', stop); await f.service.sync();
  assert.equal(f.uploads.length, 1);
});

test('Copilot refuses to merge a legacy timestamp turn when two native invocations share its clock', async t => {
  const f = await fixture(t), timestamp = Date.now() + 100;
  await f.prompt('legacy-one', 'same question', timestamp);
  const turn = f.service.store.row('SELECT id FROM turns')!;
  const key = `userPromptTransformed:${timestamp}`;
  f.service.store.db.prepare('UPDATE turns SET nativeKey=turn_key(?) WHERE id=?').run(key, String(turn.id));
  f.service.store.db.prepare('UPDATE traces SET sourceId=source_key(?)').run(`hook:native:${key}`);
  f.service.store.db.prepare('UPDATE create_contexts SET nativeTurnId=?').run(key);
  const cwd = f.service.store.row('SELECT root FROM projects')!.root;
  f.add('hook.start', { hookType: 'userPromptTransformed', hookInvocationId: 'legacy-two', input: { sessionId: 'native', cwd, timestamp, prompt: 'same question' } });
  f.add('hook.end', { hookType: 'userPromptTransformed', hookInvocationId: 'legacy-two', success: true, output: {} });
  f.add('user.message', { content: 'same question', messageId: 'legacy-two' });
  f.answer('legacy-two', 'second native answer');
  const stop = await f.stop(); await f.hook('agentStop', stop); await f.service.sync();
  assert.equal(f.service.store.rows('SELECT * FROM turns').length, 1);
  assert.equal(f.service.store.row('SELECT completedAt FROM turns WHERE id=?', String(turn.id))?.completedAt, null);
  assert.equal(f.uploads.length, 0);
  assert.match(String(f.service.store.row('SELECT error FROM copilot_receipts')?.error), /对应的已登记用户轮/);
});

test('Copilot ignores identical event IDs on replay and rejects conflicting content', async t => {
  const f = await fixture(t);
  await f.prompt('one');
  f.answer('one', 'answer');
  const answer = f.rows.find(row => row.type === 'assistant.message')!;
  const duplicate = { ...answer };
  f.rows.push(duplicate);
  const stop = await f.stop();
  assert.deepEqual((await f.replay(stop)).records?.map(record => record.message?.content), ['hello', 'answer']);

  duplicate.data = { ...(answer.data as object), content: 'conflict' };
  await f.save();
  await assert.rejects(f.replay(stop), /原生事件 ID 内容冲突/);
});

test('Copilot attributes a native user through hook invocation ancestry without transformed context', async t => {
  const f = await fixture(t);
  await f.prompt('one');
  const submitted = f.rows.find(row => row.type === 'hook.end')!;
  const injected=JSON.stringify((submitted.data as {output:unknown}).output);
  assert.match(injected,/MemOS usage guidance/);
  assert.doesNotMatch(injected,/session-id:|conversation-id:|create-context:/,'empty recall only adds static guidance');
  const native = f.rows.find(row => row.type === 'user.message')!;
  const data = native.data as Record<string, unknown>;
  delete data.transformedContent;
  data.content = 'native user representation';
  f.answer('one', 'answer');
  const stop = await f.stop();
  const replay = await f.replay(stop);
  assert.equal(replay.records?.[0]?.message?.id, 'one');
  assert.equal(replay.records?.[0]?.message?.content, 'native user representation');
  assert.equal(replay.records?.[0]?.message?.chat_time, native.timestamp);
  await f.hook('agentStop', stop); await f.service.sync();
  const user = f.uploads[0]?.messages[0];
  assert.equal(user?.id, 'one');
  assert.equal(user?.content, 'native user representation');
  assert.equal(user?.chat_time, native.timestamp);
});

test('Copilot keeps identical submissions distinct and delayed notifications on their original event ancestry', async t => {
  const f = await fixture(t);
  await f.prompt('one', 'same input'); f.answer('one', 'first'); const first = await f.stop();
  await f.prompt('two', 'same input'); f.answer('two', 'second'); const second = await f.stop();
  const older = await f.replay(first), newer = await f.replay(second);
  assert.equal(older.records?.[0]?.message?.id, 'one');
  assert.equal(newer.records?.[0]?.message?.id, 'two');
  assert.notEqual(older.turnKey, newer.turnKey);
  assert.notEqual(older.records?.[0]?.sourceId, newer.records?.[0]?.sourceId);
});

test('Copilot rejects missing native parent links even when submission text matches', async t => {
  const f = await fixture(t);
  await f.prompt('one'); f.answer('one', 'answer'); const stop = await f.stop();
  f.rows.find(row => row.type === 'user.message')!.parentId = 'unavailable-native-event';
  await f.save();
  await assert.rejects(f.replay(stop), /事件链/);
});

test('Copilot rejects overlapping submission invocations instead of selecting the newest matching text', async t => {
  const f = await fixture(t);
  await f.prompt('one'); f.answer('one', 'answer'); const stop = await f.stop();
  const startIndex = f.rows.findIndex(row => row.type === 'hook.start');
  const originalStart = f.rows[startIndex]!, originalEnd = f.rows[startIndex + 1]!, info = f.rows[startIndex + 2]!;
  const start = { ...originalStart, id: 'competing-start', parentId: originalEnd.id,
    data: { ...(originalStart.data as object), hookInvocationId: 'competing' } };
  const end = { ...originalEnd, id: 'competing-end', parentId: start.id,
    data: { ...(originalEnd.data as object), hookInvocationId: 'competing' } };
  info.parentId = end.id;
  f.rows.splice(startIndex + 2, 0, start, end);
  await f.save();
  await assert.rejects(f.replay(stop), /提交调用记录重叠/);
});

test('Copilot retains both failure details and partial output, with mirror events counted only once',async t=>{
  const f=await fixture(t);await f.prompt('u');
  const result={content:'partial output'},error={code:'E_TIMEOUT',message:'timed out'};
  f.add('tool.execution_start',{toolCallId:'root',toolName:'run',arguments:{}});
  f.add('external_tool.requested',{requestId:'mirror',toolCallId:'root'});
  f.add('external_tool.completed',{requestId:'mirror',result});
  f.add('tool.execution_complete',{toolCallId:'root',success:false,result,error});
  f.answer('u','done');
  const replay=await f.replay(await f.stop());
  const tools=replay.records!.filter(r=>r.message?.role==='tool');
  assert.equal(tools.length,1);
  assert.equal(tools[0].message!.isError,true);
  assert.deepEqual(JSON.parse(String(tools[0].message!.content)),{result,error});
});

test('Copilot separates parallel child tools from each other and from the parent answer',async t=>{
  const f=await fixture(t);await f.prompt('u');
  const child=(agentId:string,type:string,data:unknown)=>{f.add(type,data);f.rows.at(-1)!.agentId=agentId;};
  for(const id of ['alpha','beta']){
    f.add('tool.execution_start',{toolCallId:id,toolName:'task',arguments:{}});
    child('worker-'+id,'subagent.started',{toolCallId:id,agentName:'explore'});
    child('worker-'+id,'assistant.message',{content:'',toolRequests:[{toolCallId:'same',name:'read',arguments:{}}]});
    child('worker-'+id,'tool.execution_start',{toolCallId:'same',toolName:'read',arguments:{}});
  }
  for(const id of ['beta','alpha']){
    child('worker-'+id,'tool.execution_complete',{toolCallId:'same',success:true,result:{content:'output-'+id}});
    child('worker-'+id,'assistant.message',{content:'report-'+id});
    child('worker-'+id,'subagent.completed',{toolCallId:id});
    f.add('tool.execution_complete',{toolCallId:id,success:true,result:{content:'done-'+id}});
  }
  child('unowned','assistant.message',{content:'unverified child'});
  f.answer('u','main answer');
  const results=(await f.replay(await f.stop())).records!;
  const tools=results.filter(r=>r.message?.role==='tool');
  assert.equal(tools.length,4);
  assert.equal(new Set(tools.map(r=>r.message!.tool_call_id)).size,4);
  for(const id of ['alpha','beta']){
    const own=results.filter(r=>r.message?.role_id==='worker-'+id);
    assert.ok(own.length>=2);
    assert.ok(own.every(r=>r.message?.parentToolCallId===id));
    const tool=own.find(r=>r.message!.role==='tool')!.message!;
    assert.match(String(tool.content),new RegExp('output-'+id));
    assert.equal((own.find(r=>r.message!.tool_calls)?.message!.tool_calls?.[0] as any).id,tool.tool_call_id);
  }
  assert.equal(results.at(-1)!.message!.content,'main answer');
  assert.doesNotMatch(JSON.stringify(results),/unverified child/);
  for(const r of results)assert.equal(r.message!.chat_time,(r.raw as any).timestamp);
});
