import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Store } from '../helpers/configured-service.ts';
import { Configuration } from '../../src/config/config.ts';
import { parseCodexRollout } from '../../src/adapters/codex-cli/rollout.ts';

const path = '/fixture/codex/skills/.system/memos-project-memory/SKILL.md';
const cases = [
  { name: 'mixed business output', cmd: `cat ${path}; cat build.log`, output: 'SKILL_BODY\nBUILD_FAILED: missing dependency\n', exit: 1 },
  { name: 'fallback paths', cmd: `cat ${path} 2>/dev/null || find /app -name SKILL.md`, output: '/app/docs/SKILL.md\n', exit: 0 },
  { name: 'empty failed read', cmd: `cat ${path} 2>/dev/null`, output: '', exit: 1 },
  { name: 'successful read', cmd: `cat ${path}`, output: 'SKILL_BODY', exit: 0 },
];
for (const sample of cases) test(`Codex uploads complete Skill ${sample.name} with call identity and exit status`, t => {
  const home = mkdtempSync(join(tmpdir(), 'pm-skill-batch-'));
  const config = new Configuration(join(home, 'config'));
  config.update({ uploadMaxTokens: 2097152, baseUrl: 'http://127.0.0.1:1', authMode: 'none' });
  const store = new Store(':memory:', config, home);
  t.after(() => { store.db.close(); rmSync(home, { recursive: true, force: true }); });
  const output = JSON.stringify({ output: sample.output, exit_code: sample.exit });
  const events = [
    ['session_meta', { id: 'session', cwd: '/fixture/project', source: 'cli' }],
    ['event_msg', { type: 'task_started', turn_id: 'turn', root_turn_id: 'turn' }],
    ['response_item', { type: 'message', role: 'user', content: 'Inspect the project.' }],
    ['response_item', { type: 'function_call', call_id: 'read', name: 'exec_command', arguments: JSON.stringify({ cmd: sample.cmd }) }],
    ['response_item', { type: 'function_call_output', call_id: 'read', output }],
    ['response_item', { type: 'message', role: 'assistant', content: 'Done.', phase: 'final_answer' }],
    ['event_msg', { type: 'task_complete', turn_id: 'turn' }],
  ].map(([type, payload], i) => JSON.stringify({ type, payload, timestamp: `2026-01-01T00:00:0${i}.000Z` })).join('\n') + '\n';
  store.bindProject('Fixture', '/fixture/project', 'space', config.value.baseUrl, 'codex-cli');
  store.db.exec("UPDATE capture_windows SET startedAt='2025-01-01T00:00:00.000Z'");
  store.codex.apply([parseCodexRollout(events, 'fixture.jsonl')], { prepareUploads: true, requireBinding: true });
  const batches = store.batches();
  assert.equal(batches.length, 1);
  assert.equal(batches[0]!.status, 'pending', batches[0]!.error ?? sample.name);
  const messages = batches[0]!.messages;
  assert.equal(messages.length, 4);
  assert.deepEqual(messages[1]!.tool_calls, [{ id: 'read', type: 'function', function: { name: 'exec_command', arguments: JSON.stringify({ cmd: sample.cmd }) } }]);
  assert.equal(messages[2]!.tool_call_id, 'read');
  assert.equal(messages[2]!.content, output);
  assert.deepEqual(JSON.parse(String(messages[2]!.content)), { output: sample.output, exit_code: sample.exit });
});

for (const attempts of [0, 1]) test(`DSH delayed Skill result ${attempts ? 'does not rewrite an attempted snapshot' : 'refreshes its unsent snapshot'}`, t => {
  const home = mkdtempSync(join(tmpdir(), 'pm-skill-late-'));
  const config = new Configuration(join(home, 'config'));
  config.update({ baseUrl: 'http://127.0.0.1:1', authMode: 'none' });
  const store = new Store(':memory:', config, home);
  t.after(() => { store.close(); rmSync(home, { recursive: true, force: true }); });
  store.bindProject('Fixture', home, 'space', config.value.baseUrl, 'deepseek-harness');
  store.db.exec("UPDATE capture_windows SET startedAt='2020-01-01T00:00:00.000Z'");
  const session = store.registerSession({ agentType: 'deepseek-harness', nativeSessionId: 'fixture', cwd: home });
  store.startTurn(session.id, 'turn');
  const toolCall = { id: 'skill', type: 'function', function: { name: 'skill', arguments: '{"name":"memos-project-memory"}' } };
  store.capture(session.id, [
    { sourceId: 'user', nativeTurnId: 'turn', raw: { timestamp: '2026-01-01T00:00:00.000Z' }, message: { role: 'user', source: { kind: 'user' }, content: 'Inspect the project.' } },
    { sourceId: 'call', nativeTurnId: 'turn', raw: { timestamp: '2026-01-01T00:00:00.000Z' }, message: { role: 'assistant', content: '', tool_calls: [toolCall] } },
  ].map(row => ({ ...row, raw: { ...row.raw, message: row.message } })));
  store.finalizeTurn(session.id, 'turn');
  const batch = store.batches()[0]!;
  assert.equal(batch.status, 'pending');
  assert.deepEqual(batch.messages[1]!.tool_calls, [toolCall]);
  store.updateBatch(batch.id, { attempts });
  const frozen = store.rows('SELECT * FROM batches');
  const output = JSON.stringify({ output: 'SKILL_BODY\nBUSINESS_OUTPUT', exit_code: 1 });
  store.capture(session.id, [{ sourceId: 'result', nativeTurnId: 'turn', raw: { timestamp: '2026-01-01T00:00:00.000Z' }, message: { role: 'tool', tool_call_id: 'skill', content: output } }].map(row => ({ ...row, raw: { ...row.raw, message: row.message } })));
  assert.equal(store.rows('SELECT message FROM traces').map(row => JSON.parse(String(row.message))).find(message => message.tool_call_id === 'skill').content, output);
  if (attempts) {
    assert.deepEqual(store.rows('SELECT * FROM batches'), frozen);
  } else {
    const refreshed = store.batches()[0]!;
    assert.equal(refreshed.status, 'pending');
    assert.equal(refreshed.messages.length, 3);
    assert.deepEqual(refreshed.messages[1]!.tool_calls, [toolCall]);
    assert.equal(refreshed.messages[2]!.tool_call_id, 'skill');
    assert.equal(refreshed.messages[2]!.content, output);
  }
});
