import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, writeFile, appendFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { PluginService } from '../helpers/configured-service.ts';
import { createClaudeCompactionFilter } from '../../src/adapters/claude-code/compaction.ts';
import { processHook } from '../../src/adapters/_shared/hooks.ts';
import { captureUploads } from '../helpers/capture-uploads.ts';

const line = (row: unknown) => JSON.stringify({ timestamp: new Date(Date.now() + 2).toISOString(), ...row as object }) + '\n';
const user = (id: string, prompt: string, content = 'same question') => ({ uuid: id, promptId: prompt, type: 'user', message: { role: 'user', content } });
const assistant = (id: string, content: unknown[]) => ({ uuid: id, type: 'assistant', message: { role: 'assistant', content } });
const end = () => ({ type: 'system', subtype: 'stop_hook_summary', timestamp: new Date(Date.now() + 100).toISOString() });

async function setup(t: import('node:test').TestContext) {
  const dir = await mkdtemp(join(tmpdir(), 'pm-claude-'));
  const { uploads, call } = captureUploads();
  let service = new PluginService(dir, { home: dir, codexRoots: [] });
  t.after(async () => { service.close(); await rm(dir, { recursive: true, force: true }); });
  service.cloud.call = call;
  service.configure({ authMode: 'none' });
  service.store.bindProject('Claude', dir, 'space', service.config.value.baseUrl, 'claude-code');
  const path = join(dir, 'main.jsonl');
  const hook = async (name: string, extra: Record<string, unknown> = {}) => processHook('claude-code', {
    session_id: 'main', cwd: dir, prompt_id: 'p1', hook_event_name: name, transcript_path: path, ...extra,
  }, { request: event => service.event(event) });
  return { path, uploads, hook, get service() { return service; }, restart() { service.close(); service = new PluginService(dir, { home: dir, codexRoots: [] }); service.cloud.call = call; } };
}

test('Claude captures each native message once, waits for Stop flush and uploads MemOS Skill pairs with search but without thinking', async t => {
  const s = await setup(t);
  await s.hook('UserPromptSubmit', { prompt: 'same question' });
  await writeFile(s.path, line(user('u1', 'p1')));
  await s.hook('PostToolUse', { tool_use_id: 'skill', tool_name: 'Skill', tool_response: 'SKILL_BODY' });
  const records = [
    assistant('a1', [{ type: 'thinking', thinking: 'visible task reasoning' }, { type: 'tool_use', id: 'skill', name: 'Skill', input: { skill: 'memos-project-memory' } }]),
    { uuid: 'r1', type: 'user', message: { role: 'user', content: [{ type: 'tool_result', tool_use_id: 'skill', content: 'SKILL_BODY' }] } },
    assistant('a2', [{ type: 'tool_use', id: 'memory', name: 'Bash', input: { command: 'memos search --query question' } }]),
    { uuid: 'r2', type: 'user', message: { role: 'user', content: [{ type: 'tool_result', tool_use_id: 'memory', content: 'MEMORY_RESULT' }] } },
    assistant('a3', [{ type: 'tool_use', id: 'business', name: 'Bash', input: { command: 'npm test' } }]),
    { uuid: 'r3', type: 'user', message: { role: 'user', content: [{ type: 'tool_result', tool_use_id: 'business', content: 'BUSINESS_RESULT' }] } },
  ];
  await appendFile(s.path, records.map(line).join(''));
  await s.hook('PostToolUse', { tool_use_id: 'business', tool_name: 'Bash', tool_response: 'BUSINESS_RESULT' });
  await s.hook('PostToolUse', { tool_use_id: 'business', tool_name: 'Bash', tool_response: 'BUSINESS_RESULT' });
  await s.hook('Stop', { last_assistant_message: 'finished' });
  assert.equal(s.service.store.batches().length, 0, 'Stop cannot freeze a transcript before the final message is flushed');
  s.restart();
  await appendFile(s.path, line(assistant('final', [{ type: 'text', text: 'finished' }])) + line(end()));
  await s.service.sync();
  const batch = s.service.store.batches()[0]!;
  assert.equal(batch.status, 'accepted'); assert.equal(batch.attempts, 1);
  assert.deepEqual(s.uploads[0]?.space_ids, ['space']);
  assert.deepEqual(s.uploads[0]?.messages, batch.messages.map(message =>
    message.role === 'assistant' && message.tool_calls?.length ? { ...message, content: message.content ? [{type:'text',text:message.content}] : [] } : message));
  const raw = s.service.store.rows('SELECT id,sourceId,raw,message FROM traces ORDER BY id');
  assert.equal(raw.length, 8); assert.equal(new Set(raw.map(r => r.sourceId)).size, 8);
  assert.equal(batch.messages.filter(m => m.role === 'user').length, 1);
  assert.deepEqual(batch.messages.map(m => m.role), ['user','assistant','tool','assistant','tool','assistant','tool','assistant']);
  assert.doesNotMatch(JSON.stringify([raw,batch.messages,s.uploads]), /visible task reasoning/);
  for (const expected of ['BUSINESS_RESULT','finished','MEMORY_RESULT','memos search']) assert.ok(JSON.stringify(batch.messages).includes(expected));
  assert.match(JSON.stringify(raw), /SKILL_BODY/);
  assert.equal(batch.messages.find(m => m.tool_call_id === 'skill')!.content, 'SKILL_BODY');
  assert.ok(batch.messages.some(m => m.tool_calls?.some(c => (c as { id?: string }).id === 'skill')));
  await s.hook('Stop', { last_assistant_message: 'finished' }); await s.service.sync();
  assert.equal(s.service.store.rows('SELECT * FROM claude_receipts').length, 0);
  assert.equal(s.service.store.batches().length, 1); assert.equal(s.uploads.length, 1);
  assert.deepEqual(s.service.store.rows('SELECT id,sourceId,raw,message FROM traces ORDER BY id'), raw);
  await s.hook('UserPromptSubmit', { prompt_id: 'p2', prompt: 'same question' });
  await appendFile(s.path, line(user('u2', 'p2')) + line(assistant('final2', [{ type: 'text', text: 'second reply' }])));
  await s.hook('Stop', { prompt_id: 'p2', last_assistant_message: 'second reply' });
  assert.equal(s.service.store.batches().length, 1, 'the previous turn summary cannot complete this turn');
  await appendFile(s.path, line(end())); await s.service.sync();
  assert.equal(s.service.store.batches().length, 2);
  assert.equal(s.service.store.batches()[1]!.messages.filter(m => m.role === 'user').length, 1);
});

const compactBoundary = { type: 'system', subtype: 'compact_boundary', compactMetadata: { trigger: 'manual' }, uuid: 'boundary' };
const compactSummary = { ...user('summary', 'pc', 'INTERNAL SUMMARY'), parentUuid: 'boundary', isCompactSummary: true };
const compactCommand = '<command-name>/compact</command-name>\n<command-message>compact</command-message>\n<command-args></command-args>';
const manualCompact = [
  compactBoundary, compactSummary,
  { ...user('hint', 'pc', '<local-command-caveat>host only</local-command-caveat>'), isMeta: true },
  user('cmd', 'pc', compactCommand),
  user('echo', 'pc', '<local-command-stdout>Compacted</local-command-stdout>'),
];

test('Claude manual compaction never creates a task, including an otherwise empty transcript', async t => {
  const s = await setup(t);
  await writeFile(s.path, manualCompact.map(line).join(''));
  await s.hook('PreCompact', { prompt_id: 'pc', trigger: 'manual' });
  await s.hook('SessionEnd', { prompt_id: 'pc' });
  await s.service.sync();
  for (const table of ['turns', 'traces', 'claude_receipts', 'batches']) assert.equal(s.service.store.rows('SELECT * FROM ' + table).length, 0, table);
  assert.equal(s.uploads.length, 0);
});

test('Claude skips compact wrappers only with a matching manual boundary and keeps the genuine Stop evidence', async t => {
  const s = await setup(t);
  const time = new Date(Date.now() + 10).toISOString();
  const first = { ...user('u1', 'p1', compactCommand), timestamp: time };
  await writeFile(s.path, [first, ...manualCompact,
    { type: 'api-request-blob', message: { role: 'user', content: 'INTERNAL REQUEST' } },
    { ...user('auto', 'p1', 'INTERNAL AUTO'), isCompactSummary: true },
  ].map(line).join(''));
  await s.hook('UserPromptSubmit', { prompt: compactCommand });
  await s.hook('Stop', { last_assistant_message: 'done' });
  assert.equal(s.service.store.rows('SELECT * FROM turns').length, 1);
  assert.equal(s.service.store.rows('SELECT * FROM traces').length, 1);
  assert.equal(s.service.store.batches().length, 0);
  assert.equal(s.service.store.rows('SELECT * FROM claude_receipts').length, 1);
  await appendFile(s.path, line(assistant('a1', [{ type: 'text', text: 'done' }])));
  await s.service.sync();
  assert.equal(s.service.store.batches().length, 0);
  await appendFile(s.path, line(end()));
  await s.service.sync();
  await s.hook('Stop', { last_assistant_message: 'done' });
  await s.service.sync();
  const rows = s.service.store.rows('SELECT conversationId,message FROM traces ORDER BY id');
  assert.equal(rows.length, 2);
  assert.equal(rows[0]!.conversationId, rows[1]!.conversationId);
  const message = JSON.parse(String(rows[0]!.message));
  assert.equal(message.content, compactCommand);
  assert.equal(message.chat_time, time);
  assert.equal(s.service.store.rows('SELECT * FROM claude_receipts').length, 0);
  assert.equal(s.uploads.length, 1);
  assert.doesNotMatch(JSON.stringify(s.uploads), /INTERNAL|local-command-stdout/);
});

test('Claude empty compact notifications do not leave a retry or consume a later prompt receipt', async t => {
  const s = await setup(t);
  await s.hook('PreCompact', { trigger: 'manual' });
  assert.equal(s.service.store.rows('SELECT * FROM claude_receipts').length, 0);
  await writeFile(s.path, '');
  await s.hook('PreCompact', { trigger: 'auto' });
  assert.equal(s.service.store.rows('SELECT * FROM claude_receipts').length, 0);
  await s.hook('UserPromptSubmit', { prompt: 'next' });
  await appendFile(s.path, manualCompact.map(line).join(''));
  await s.service.sync();
  assert.equal(s.service.store.rows('SELECT * FROM claude_receipts').length, 1);
  await appendFile(s.path, line(user('real', 'p1', 'next')));
  await s.service.sync();
  assert.equal(s.service.store.rows('SELECT * FROM claude_receipts').length, 0);
  assert.equal(s.service.store.rows('SELECT * FROM traces').length, 1);
});

test('Claude keeps quoted commands without matching manual compression evidence', () => {
  const command = user('cmd', 'pc', compactCommand);
  const output = user('echo', 'pc', '<local-command-stdout>Compacted</local-command-stdout>');
  for (const [boundary, summary, candidate] of [
    [{ ...compactBoundary, compactMetadata: { trigger: 'auto' } }, compactSummary, command],
    [compactBoundary, { ...compactSummary, parentUuid: 'elsewhere' }, command],
    [compactBoundary, compactSummary, { ...command, promptId: 'another' }],
    [compactBoundary, compactSummary, { ...command, promptSource: 'sdk' }],
    [compactBoundary, compactSummary, { ...command, turnOrigin: 'human' }],
    [compactBoundary, compactSummary, user('literal', 'pc', '/compact')],
    [compactBoundary, compactSummary, output],
  ] as const) {
    const skip = createClaudeCompactionFilter();
    assert.equal(skip(boundary), true);
    assert.equal(skip(summary), true);
    assert.equal(skip(candidate), false);
    assert.equal(skip(output), false);
  }
});
