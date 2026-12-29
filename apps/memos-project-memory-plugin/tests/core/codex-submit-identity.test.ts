import { test, type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, mkdir, writeFile, appendFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { codexProject, PluginService } from '../helpers/configured-service.ts';
import type { AgentEvent } from '../../src/adapters/types.ts';

const timestamp = (n: number) => `2026-12-10T01:00:${String(n).padStart(2, '0')}.000Z`;
const row = (type: string, payload: object, n: number) => ({ type, payload, timestamp: timestamp(n) });
const start = (turn: string, n: number) => row('event_msg', { type: 'task_started', turn_id: turn, root_turn_id: turn }, n);
const user = (turn: string, n: number) => row('response_item', { type: 'message', id: `user-${turn}`, role: 'user', content: `question-${turn}` }, n);
const end = (turn: string, n: number) => row('event_msg', { type: 'task_complete', turn_id: turn }, n);
const jsonl = (rows: unknown[]) => rows.map(value => JSON.stringify(value)).join('\n') + '\n';

async function setup(t: TestContext) {
  const home = await mkdtemp(join(tmpdir(), 'memos-codex-submit-'));
  const root = join(home, 'project'), sources = join(home, 'sessions');
  await mkdir(root); await mkdir(sources);
  const service = new PluginService(join(home, 'data'), { home, codexRoots: [sources] });
  t.after(async () => { await service.stop(); await rm(home, { recursive: true, force: true }); });
  const native = codexProject(service.store, root, ['native']);
  service.store.bindProject(native.name, root, 'space', service.config.value.baseUrl, 'codex-cli', '', false, native);
  service.store.db.exec("UPDATE agent_capture_periods SET startedAt='2025-01-01T00:00:00.000Z'; UPDATE capture_windows SET startedAt='2025-01-01T00:00:00.000Z'");
  const path = join(sources, 'rollout-native.jsonl');
  await writeFile(path, jsonl([row('session_meta', { id: 'native', cwd: root, source: 'cli' }, 0), start('old', 1), user('old', 2), end('old', 3)]));
  await service.codex.flush(true);
  const event = (nativeTurnId?: string): AgentEvent => ({ agentType: 'codex-cli', nativeSessionId: 'native', cwd: root,
    event: 'turn-start', ...(nativeTurnId !== undefined ? { nativeTurnId } : {}),
    raw: { hook_event_name: 'UserPromptSubmit', transcript_path: path, prompt: 'new question', timestamp: timestamp(7) } });
  return { service, path, event };
}

for (const newTurnFlushed of [false, true]) test(`Codex submit without a native turn ID never borrows ${newTurnFlushed ? 'the latest readable' : 'the preceding'} rollout turn`, async t => {
  const { service, path, event } = await setup(t);
  const before = service.store.contextForCodex('native');
  assert.ok(before);
  if (newTurnFlushed) await appendFile(path, jsonl([start('new', 4), user('new', 5)]));
  assert.equal(await service.codex.context(event()), undefined);
  assert.equal(service.store.rows("SELECT * FROM codex_context_reservations WHERE nativeSessionId='native'").length, 0);
  assert.equal(service.store.rows("SELECT * FROM codex_receipts WHERE json_extract(event,'$.raw.hook_event_name')='UserPromptSubmit'").length, 1,
    'the observational receipt must still be admitted');
  if (newTurnFlushed) {
    await service.codex.flush();
    const captured = service.store.row("SELECT message FROM traces WHERE json_extract(message,'$.content')='question-new'");
    assert.equal(JSON.parse(String(captured?.message)).chat_time, timestamp(5));
  }
});

test('Codex submit with a reliable new ID reserves that exact turn before its rollout body is flushed', async t => {
  const { service, event } = await setup(t);
  const before = service.store.contextForCodex('native');
  const next = await service.codex.context(event('new'));
  assert.ok(next);
  assert.notEqual(next.conversationId, before?.conversationId);
  assert.deepEqual(service.store.contextForCodex('native', 'new'), next);
  assert.equal(service.store.row("SELECT count(*) AS n FROM traces WHERE json_extract(message,'$.content')='new question'")?.n, 0,
    'context reservation must not synthesize a user trace');
});
