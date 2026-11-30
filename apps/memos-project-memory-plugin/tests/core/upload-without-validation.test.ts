import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { PluginService } from '../../src/server/service.ts';
import type { Message } from '../../src/adapters/types.ts';
import { captureUploads } from '../helpers/capture-uploads.ts';

const cases: [string, Message[]][] = [
  ['missing tool identity', [
    { role: 'assistant', content: '', tool_calls: [{ type: 'function', function: { name: 'Read', arguments: '{"path":"README.md"}' } }] },
    { role: 'tool', content: 'PROJECT_OUTPUT' },
  ]],
  ['duplicate message identities', [
    { role: 'user', id: 'duplicate', content: 'Inspect the project.' },
    { role: 'assistant', id: 'duplicate', content: 'PROJECT_OUTPUT' },
  ]],
  ['incomplete member metadata', [
    { role: 'assistant', role_name: 'Fixture', content: 'PROJECT_OUTPUT' },
  ]],
];

for (const [name, messages] of cases) test(`upload sends ${name} without local format rejection`, async t => {
  const home = await mkdtemp(join(tmpdir(), 'pm-no-validation-'));
  const service = new PluginService(join(home, 'data'), { home, codexRoots: [] });
  t.after(async () => { service.close(); await rm(home, { recursive: true, force: true }); });
  service.configure({ authMode: 'none' });
  const { uploads, call } = captureUploads();
  service.cloud.call = call;
  service.store.bindProject('Fixture', home, 'space', service.config.value.baseUrl, 'test-host');
  service.store.db.exec("UPDATE capture_windows SET startedAt='2020-01-01T00:00:00.000Z'");
  const identity = { agentType: 'test-host', nativeSessionId: 'fixture', cwd: home, turnKey: 'turn' };
  await service.event({ ...identity, event: 'turn-start', records: messages.map((message, i) => ({
    sourceId: `source-${i}`, raw: { timestamp: new Date().toISOString() }, message,
  })) });
  await service.event({ ...identity, event: 'turn-end' });
  const batch = service.store.batches()[0]!;
  assert.equal(batch.status, 'pending', batch.error ?? name);
  await service.sync();
  assert.equal(uploads.length, 1);
  assert.equal(service.store.batches()[0]!.status, 'completed');
  assert.equal(uploads[0]!.messages.length, messages.length);
  await service.sync();
  assert.equal(uploads.length, 1, 'accepted messages must not be sent again');
  assert.equal(service.store.batches().length, 1, 'reuse the source batch with missing fields');
  if (name === 'missing tool identity') {
    assert.equal((uploads[0]!.messages[0]!.tool_calls![0] as { id?: string }).id, undefined);
    assert.equal(uploads[0]!.messages[1]!.tool_call_id, undefined);
  } else if (name === 'duplicate message identities') {
    assert.deepEqual(uploads[0]!.messages.map(m => m.id), ['duplicate', 'duplicate']);
  } else {
    assert.equal(uploads[0]!.messages[0]!.role_name, 'Fixture');
    assert.equal(uploads[0]!.messages[0]!.role_id, undefined);
  }
});
