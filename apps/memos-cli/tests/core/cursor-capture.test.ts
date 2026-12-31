import { cloudMessages } from '../../src/cloud/message-ids.ts';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdir, mkdtemp, readdir, writeFile, appendFile, rm } from 'node:fs/promises';
import { createHash } from 'node:crypto';
import { DatabaseSync } from 'node:sqlite';
import { dirname, join } from 'node:path';
import { tmpdir } from 'node:os';
import { PluginService } from '../helpers/configured-service.ts';
import { recoverCaptures, stageCapture } from '../../src/adapters/_shared/capture-inbox.ts';
import type { AgentEvent } from '../../src/adapters/types.ts';
import { processHook } from '../../src/adapters/_shared/hooks.ts';
import { captureUploads } from '../helpers/capture-uploads.ts';

const line = (row: unknown) => JSON.stringify(row) + '\n';
const native = (role: string, text: string) => ({ role, message: { content: [{ type: 'text', text }] } });

async function fixture(t: import('node:test').TestContext) {
  const home = await mkdtemp(join(tmpdir(), 'pm-cursor-completion-'));
  const { uploads, call } = captureUploads();
  let service = new PluginService(join(home, 'data'), { home, codexRoots: [] });
  t.after(async () => { service.close(); await rm(home, { recursive: true, force: true }); });
  service.cloud.call = call;
  service.configure({ authMode: 'none' });
  service.store.bindProject('Cursor', home, 'space', service.config.value.baseUrl, 'cursor-cli');
  const path = join(home, 'transcript.jsonl');
  await writeFile(path, line(native('user', 'old task')) + line(native('assistant', 'old answer')) + line({ type: 'turn_ended', status: 'success' }));
  const hook = (name: string, extra: Record<string, unknown> = {}, generation = 'turn-1', request = service.event.bind(service)) => processHook('cursor-cli', {
    conversation_id: 'cursor-session', generation_id: generation, workspace_roots: [home], hook_event_name: name, transcript_path: path, ...extra,
  }, { env: { HOME: home }, request });
  return { path, hook, uploads, get service() { return service; }, restart() { service.close(); service = new PluginService(join(home, 'data'), { home, codexRoots: [] }); service.cloud.call = call; } };
}

test('Cursor stop before answer flush never uploads a partial turn; long native answer completes without a timed wait', async t => {
  const f = await fixture(t);
  await f.hook('beforeSubmitPrompt', { prompt: 'new task' });
  await appendFile(f.path, line(native('user', 'new task')));
  await f.hook('stop', { status: 'completed' });
  await f.service.sync();
  assert.equal(f.uploads.length, 0);
  assert.equal(f.service.store.batches().length, 0);
  const answer = '完整回答'.repeat(1000), encoded = line(native('assistant', answer));
  await appendFile(f.path, encoded.slice(0, encoded.length - 15));
  await f.service.sync(); assert.equal(f.service.store.batches().length, 0);
  await appendFile(f.path, encoded.slice(encoded.length - 15) + line({ type: 'turn_ended', status: 'success' }));
  await f.service.sync();
  const batch = f.service.store.batches()[0]!;
  assert.equal(batch.status, 'accepted');
  assert.equal(batch.messages.at(-1)?.content, answer);
  assert.doesNotMatch(JSON.stringify(batch.messages), /old task|old answer/);
  await f.hook('afterAgentResponse', { text: answer });
  await f.hook('stop', { status: 'completed' }); await f.service.sync();
  assert.equal(f.service.store.batches().length, 1);
  assert.deepEqual(f.uploads.map(upload => upload.space_ids), [['space']]);
  assert.equal(f.service.store.rows("SELECT * FROM traces WHERE json_extract(message,'$.role')='assistant'").length, 1);
});

for (const terminal of ['stop', 'sessionEnd']) {
  test(`Cursor retains an early ${terminal} until the matching generation arrives after restart`, async t => {
    const f = await fixture(t), home = dirname(f.path), data = join(home, 'data');
    const append = (task: string) => appendFile(f.path, [
      native('user', task), native('assistant', task + ' answer'), { type: 'turn_ended', status: 'success' },
    ].map(line).join(''));
    await f.hook('beforeSubmitPrompt', { prompt: 'first' });
    await append('first');
    await f.hook('stop');
    await f.service.sync();
    assert.equal(f.uploads.length, 1);

    // Capture the source offset at submission, but delay delivery to the service.
    let start!: AgentEvent;
    await f.hook('beforeSubmitPrompt', { prompt: 'next' }, 'turn-2', async event => {
      start = event;
      return { sessionId: '', conversationId: null, context: '', overview: '' };
    });
    await append('next');
    const end = { status: 'completed', reason: 'completed' };
    await f.hook(terminal, end, 'turn-2', async event => {
      assert.ok(await stageCapture(event, data, home));
      const result = await f.service.event(event);
      assert.ok(!result.captured, 'an existing session cannot acknowledge a missing generation');
      return result;
    });
    const replay = () => recoverCaptures(data, home, event => f.service.recoverTrace(event), error => { throw error; }, Date.now() + 60_000);
    await replay();
    assert.equal((await readdir(join(data, 'capture-inbox'))).length, 1);
    f.restart();
    assert.ok(await f.service.recoverTrace(start));
    await replay();
    await f.service.sync();
    assert.deepEqual(await readdir(join(data, 'capture-inbox')), []);
    assert.deepEqual(f.uploads.map(upload => upload.messages.map(m => m.content)), [['first', 'first answer'], ['next', 'next answer']]);
    await f.hook(terminal, end, 'turn-2', async event => {
      const result = await f.service.event(event);
      assert.ok(result.captured);
      return result;
    });
    await f.service.sync();
    assert.equal(f.service.store.rows('SELECT id FROM traces').length, 4);
    assert.equal(f.uploads.length, 2);
  });
}

async function writeChat(home: string, rows: unknown[]) {
  const folder = join(home, '.cursor/chats', createHash('md5').update(home).digest('hex'), 'cursor-session');
  await mkdir(folder, { recursive: true });
  const db = new DatabaseSync(join(folder, 'store.db'));
  db.exec('CREATE TABLE blobs(id TEXT PRIMARY KEY,data BLOB); CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT)');
  const blob = (data: Buffer) => {
    const hash = createHash('sha256').update(data).digest();
    db.prepare('INSERT INTO blobs VALUES(?,?)').run(hash.toString('hex'), data);
    return hash;
  };
  const root = blob(Buffer.concat(rows.flatMap(row => [Buffer.from([10, 32]), blob(Buffer.from(JSON.stringify(row)))])));
  db.prepare('INSERT INTO meta VALUES(?,?)').run('0', Buffer.from(JSON.stringify({ agentId: 'cursor-session', latestRootBlobId: root.toString('hex') })).toString('hex'));
  db.close();
}

test('Cursor joins anonymous skill reads and restores a hookless discovery result from its own generation', async t => {
  const f = await fixture(t), home = dirname(f.path);
  const reads = [{ path: '/one/SKILL.md' }, { path: '/two/SKILL.md', limit: 8 }];
  const discovery = { pattern: 'memos' };
  const call = (toolCallId: string, toolName: string, args: unknown) => ({ type: 'tool-call', toolCallId, toolName, args });
  const result = (id: string, body: string) => ({ role: 'tool', id, content: [{ type: 'tool-result', toolCallId: id, toolName: 'GetDynamicTools', result: body }] });
  const user = (requestId: string) => ({ role: 'user', providerOptions: { cursor: { requestId } } });
  const rows = [user('previous'), { role: 'assistant', content: [call('other', 'GetDynamicTools', discovery)] }, result('other', 'wrong turn'),
    user('turn-1'), { role: 'assistant', content: [call('read1', 'Read', reads[0]), call('read2', 'Read', reads[1]), call('dynamic', 'GetDynamicTools', discovery)] },
    result('dynamic', 'native discovery result')];
  await writeChat(home, rows);
  await f.hook('beforeSubmitPrompt', { prompt: 'task' });
  for (const [i, input] of reads.entries()) {
    await f.hook('postToolUse', { tool_name: 'Read', tool_use_id: 'read' + (i + 1), tool_input: input, tool_output: 'private skill body' });
  }
  await appendFile(f.path, [native('user', 'task'), { role: 'assistant', message: { content: [
    ...reads.map(input => ({ type: 'tool_use', name: 'Read', input })), { type: 'tool_use', name: 'GetDynamicTools', input: discovery },
  ] } }, native('assistant', 'done'), { type: 'turn_ended', status: 'success' }].map(line).join(''));
  await f.hook('stop'); await f.service.sync();
  const batch = f.service.store.batches()[0]!;
  assert.equal(batch.status, 'accepted');
  assert.deepEqual(batch.messages.flatMap(m => m.tool_calls ?? []).map(c => (c as {id: string}).id), ['read1', 'read2', 'dynamic']);
  assert.deepEqual(batch.messages.filter(m => m.role === 'tool').map(m => m.tool_call_id).sort(), ['dynamic', 'read1', 'read2']);
  assert.equal(batch.messages.find(m => m.tool_call_id === 'dynamic')?.content, 'native discovery result');
  assert.doesNotMatch(JSON.stringify(batch.messages), /wrong turn/);
  for (const [index, input] of reads.entries()) {
    const id = 'read' + (index + 1);
    const call = batch.messages.flatMap(m => m.tool_calls ?? []).find(value => (value as { id: string }).id === id) as { function: { name: string; arguments: string } };
    assert.equal(call.function.name, 'Read');
    assert.deepEqual(JSON.parse(call.function.arguments), input);
    assert.equal(batch.messages.find(m => m.tool_call_id === id)?.content, 'private skill body');
  }
  assert.deepEqual(f.uploads[0]!.messages, cloudMessages(batch.messages));
});

test('Cursor preserves third-party Skill reads and uploads unresolved calls without inventing IDs', async t => {
  for (const [count, limit] of [[1, 7], [2, 7], [1, 9]]) {
    const f = await fixture(t);
    const input = { path: '/same/SKILL.md', limit: 7 };
    await f.hook('beforeSubmitPrompt', { prompt: 'read task' });
    await f.hook('postToolUse', { tool_name: 'Read', tool_use_id: 'known', tool_input: input, tool_output: 'private' });
    await appendFile(f.path, [native('user', 'read task'), { role: 'assistant', message: { content:
      Array.from({ length: count }, () => ({ type: 'tool_use', name: 'Read', input: { ...input, limit } })) } },
      native('assistant', 'done'), { type: 'turn_ended', status: 'success' }].map(line).join(''));
    await f.hook('stop'); await f.service.sync();
    const batch = f.service.store.batches()[0]!;
    const matched = count === 1 && limit === input.limit;
    assert.equal(batch.status, 'accepted');
    assert.equal(batch.error, null);
    assert.deepEqual(f.service.store.rows('SELECT status FROM batch_deliveries').map(row => row.status), ['accepted']);
    assert.equal(f.uploads.length, 1);
    const uploadedCalls = batch.messages.flatMap(m => m.tool_calls ?? []) as { id?: string; function: { name: string; arguments: string } }[];
    assert.ok(uploadedCalls.every(call => call.function.name === 'Read'));
    assert.equal(uploadedCalls.filter(call => call.id === undefined).length, matched ? 0 : count);
    assert.ok(uploadedCalls.every(call => call.id === undefined || call.id === 'known'));
    assert.ok(uploadedCalls.some(call => call.id === 'known' && JSON.stringify(JSON.parse(call.function.arguments)) === JSON.stringify(input)));
    assert.equal(batch.messages.find(m => m.tool_call_id === 'known')?.content, 'private');
    assert.deepEqual(f.uploads[0]!.messages, cloudMessages(batch.messages));
    const stored = f.service.store.rows('SELECT sourceId,message FROM traces').map(row => ({ sourceId: String(row.sourceId), message: JSON.parse(String(row.message)) }));
    const hookCall = stored.find(row => row.sourceId === 'hook:cursor-session:tool-call:known')?.message.tool_calls?.[0];
    assert.equal(hookCall?.function.name, 'Read');
    assert.deepEqual(JSON.parse(hookCall?.function.arguments), input);
    assert.equal(stored.find(row => row.message.tool_call_id === 'known')?.message.content, 'private');
  }
});

test('Cursor keeps pause-overlapping rounds local across restart and exposes them only to a later automatic history selection', async t => {
  const f = await fixture(t);
  const nativeTimes = new Map<string, string>();
  const timed = (role: string, text: string) => {
    const timestamp = new Date().toISOString(); nativeTimes.set(text, timestamp);
    return { ...native(role, text), timestamp };
  };
  const submit = async (key: string) => {
    await f.hook('beforeSubmitPrompt', { prompt: key }, key);
    await appendFile(f.path, line(timed('user', key)));
  };
  const finish = async (key: string) => {
    await appendFile(f.path, line(timed('assistant', key + ' answer')) + line({ type: 'turn_ended', status: 'success' }));
    await f.hook('stop', { status: 'completed' }, key);
  };
  await submit('crossing');
  f.service.configure({ paused: true });
  await finish('crossing');
  await submit('paused');
  await f.hook('stop', { status: 'completed' }, 'paused');
  await f.service.sync();
  f.restart();
  f.service.configure({ paused: false });
  await appendFile(f.path, line(timed('assistant', 'paused answer')) + line({ type: 'turn_ended', status: 'success' }));
  await f.service.sync();
  assert.equal(f.uploads.length, 0);
  await submit('resumed');
  await finish('resumed');
  await f.service.sync();
  assert.deepEqual(f.uploads.flatMap(body => body.messages.map(m => m.content)), ['resumed', 'resumed answer']);
  const scope = f.service.store.memory.all()[0]!;
  const selection = await f.service.history.selectTurns(scope.id, '2000-01-01T00:00:00.000Z', new Date(Date.now() + 1000).toISOString(), 10);
  const records = (await f.service.history.materializeSelected(scope.id, selection.turns, new Date(Date.now() + 1000).toISOString())).records;
  const materialized = records.map(record => JSON.parse(String(f.service.store.row('SELECT message FROM traces WHERE sourceId=source_key(?)', record.sourceId)!.message)));
  const text = (message: { content: string | { text?: string }[] }) => typeof message.content === 'string' ? message.content : message.content.map(part => part.text ?? '').join('');
  assert.deepEqual(materialized.map(text), ['crossing', 'crossing answer', 'paused', 'paused answer', 'resumed', 'resumed answer']);
  assert.ok(materialized.every(message => message.chat_time === nativeTimes.get(text(message))));
  assert.deepEqual(f.uploads.flatMap(body => body.messages.map(m => m.content)), ['resumed', 'resumed answer']);
});

test('Cursor rolls back a failed finalization including Hook replacement and retries the same receipt once', async t => {
  const f = await fixture(t);
  await f.hook('beforeSubmitPrompt', { prompt: 'retry task' });
  await f.hook('afterAgentResponse', { text: 'retry answer' });
  const store = f.service.store;
  const traces = () => store.rows('SELECT id,sourceId,message,raw,batchId FROM traces ORDER BY id');
  const before = traces();
  assert.ok(before.some(row => JSON.parse(String(row.raw)).hook_event_name === 'afterAgentResponse'));
  await appendFile(f.path, [native('user', 'retry task'), native('assistant', 'retry answer'), { type: 'turn_ended', status: 'success' }].map(line).join(''));
  store.db.exec("CREATE TEMP TRIGGER reject_cursor_commit BEFORE DELETE ON cursor_receipts BEGIN SELECT RAISE(ABORT, 'injected commit failure'); END");
  await f.hook('stop');
  assert.deepEqual(traces(), before);
  assert.equal(store.row('SELECT completedAt FROM turns')?.completedAt, null);
  assert.equal(store.row('SELECT error FROM cursor_receipts')?.error, 'injected commit failure');
  assert.equal(store.batches().length, 0);
  assert.equal(f.uploads.length, 0);

  store.db.exec('DROP TRIGGER reject_cursor_commit');
  await f.service.sync();
  await f.service.sync();
  assert.deepEqual(f.uploads.map(upload => upload.messages.map(message => message.content)), [['retry task', 'retry answer']]);
  assert.equal(store.batches().length, 1);
  assert.equal(store.row('SELECT id FROM cursor_receipts'), undefined);
  assert.equal(traces().filter(row => JSON.parse(String(row.raw)).hook_event_name === 'afterAgentResponse').length, 0);
});

test('legacy Cursor associates partial shell output only with an interrupted call of the same generation', async t => {
  const f=await fixture(t);
  await f.hook('beforeSubmitPrompt',{prompt:'shell'});
  await appendFile(f.path,line(native('user','shell')));
  const shell=(id:string)=>({tool_name:'Shell',tool_use_id:id,tool_input:{command:'demo'}});
  const interrupt=(id:string)=>f.hook('postToolUseFailure',{...shell(id),error_message:'Command was aborted',is_interrupt:true});
  const output=(id:string)=>f.hook('afterShellExecution',{tool_use_id:id,command:'demo',output:'partial-'+id});
  await output('first');await output('first');await interrupt('first');
  await interrupt('second');await output('second');
  await output('ok');await f.hook('postToolUse',{...shell('ok'),tool_output:'success'});
  await output('unused');
  await f.hook('afterShellExecution',{command:'demo',output:'unattributed'});
  await f.hook('afterShellExecution',{tool_use_id:'other',command:'demo',output:'stale'},'old-turn');
  await interrupt('other');
  await appendFile(f.path,line(native('assistant','done'))+line({type:'turn_ended',status:'success'}));
  await f.hook('stop',{status:'completed'});await f.service.sync();
  const messages=f.service.store.batches()[0]!.messages;
  assert.equal(messages.flatMap(m=>m.tool_calls??[]).length,4);
  const results=messages.filter(m=>m.role==='tool');
  assert.equal(results.length,4);
  for(const id of ['first','second']){
    const result=results.find(m=>m.tool_call_id===id)!;
    assert.ok(String(result.content).includes('partial-'+id));
    assert.ok(String(result.content).includes('Command was aborted'));
  }
  assert.doesNotMatch(JSON.stringify(results),/partial-ok|unused|unattributed|stale/);
});
