import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, mkdir, writeFile, appendFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { PluginService } from '../../src/server/service.ts';
import { installAdapter } from '../../src/adapters/installer.ts';
import { DoubaoHost } from '../../src/adapters/doubao-work/host.ts';
import { ack, metadata, lifecycle, logName } from '../helpers/doubao-log.ts';

for (const complete of [false, true]) test(`installed Doubao initializes a ${complete ? 'just completed' : 'running'} project without a Skill call and ignores historical projects`, async t => {
  const home = await mkdtemp(join(tmpdir(), 'pm-auto-doubao-')), root = join(home, 'current-project');
  await installAdapter('doubao-work', { home });
  const service = new PluginService(join(home, 'data'), { home, codexRoots: [] });
  t.after(async () => { await service.stop(); await rm(home, { recursive: true, force: true }); });
  let creates = 0;
  service.cloud.call = async (endpoint, input) => {
    assert.equal(endpoint, 'create/space'); assert.deepEqual(input, { space_name: 'current-project' }); creates++;
    return { space_id: 'space' } as any;
  };
  service.configure({ apiKey: 'fixture-key' });
  const directory = new DoubaoHost(home).directory;
  await mkdir(directory, { recursive: true });
  const startedAt = Date.now() - 1000;
  await writeFile(join(directory, logName()), ack('10', '20', 1) + metadata('10', root, '30', startedAt) + lifecycle('10', '20', '30')
    + (complete ? lifecycle('10', '20', '30', true) : '')
    + ack('11', '21', 1) + metadata('11', join(home, 'history-only'), '31', startedAt - 1000)
    + lifecycle('11', '21', '31', false, {}, startedAt - 1000) + lifecycle('11', '21', '31', true, {}, startedAt - 500));
  await service.doubao.configure();
  await t.waitFor(() => assert.deepEqual(service.store.memory.resolve('doubao-work', root)?.spaceIds, ['space']));
  assert.equal(creates, 1);
  assert.equal(service.store.memory.resolve('doubao-work', join(home, 'history-only')), undefined);
  assert.equal(service.store.rows('SELECT * FROM auto_history_jobs').length, 1);
});

for (const complete of [false, true]) test(`Prime initializes a ${complete ? 'just completed' : 'running'} session and retains the original user timestamp`, async t => {
  const home = await mkdtemp(join(tmpdir(), 'pm-auto-prime-')), root = join(home, 'current-project');
  await installAdapter('prime-agent', { home });
  const directory = join(home, '.prime/agent/sessions'); await mkdir(directory, { recursive: true });
  const path = join(directory, 'native.jsonl'), time = new Date(Date.now() - 1000).toISOString();
  await writeFile(path, [{ type: 'session', id: 'native', cwd: root, rlmDepth: 0 },
    { type: 'message', id: 'user', parentId: null, timestamp: time, message: { role: 'user', content: 'ordinary conversation' } },
  ].map(row => JSON.stringify(row)).join('\n') + '\n');
  await writeFile(join(directory, 'old.jsonl'), JSON.stringify({ type: 'session', id: 'old', cwd: join(home, 'history-only'), rlmDepth: 0 }) + '\n');
  const service = new PluginService(join(home, 'data'), { home, codexRoots: [] });
  t.after(async () => { await service.stop(); await rm(home, { recursive: true, force: true }); });
  service.configure({ apiKey: 'fixture-key' });
  let creates = 0;
  service.cloud.call = async (endpoint, input) => {
    assert.equal(endpoint, 'create/space'); assert.deepEqual(input, { space_name: 'current-project' }); creates++;
    return { space_id: 'space' } as any;
  };
  if (complete) await appendFile(path, JSON.stringify({ type: 'message', id: 'answer', parentId: 'user',
    timestamp: new Date().toISOString(), message: { role: 'assistant', content: 'done', stopReason: 'stop' } }) + '\n');
  service.prime.readStatus = async () => [{ sessionId: 'native', sessionFile: path, cwd: root, isSessionActive: !complete,
    activity: complete ? 'idle' : 'busy', isStreaming: false, isCompacting: false, unfinishedActionCount: 0,
    sessionActions: { queuedCount: 0, steering: [], followUps: [] } }];
  await service.prime.flush();
  assert.equal(creates, 1);
  assert.deepEqual(service.store.memory.resolve('prime-agent', root)?.spaceIds, ['space']);
  const message = service.store.row("SELECT message FROM traces WHERE json_extract(message,'$.content')='ordinary conversation'");
  assert.equal(JSON.parse(String(message?.message)).chat_time, time);
  assert.equal(service.store.memory.resolve('prime-agent', join(home, 'history-only')), undefined);
  assert.equal(service.store.rows('SELECT * FROM auto_history_jobs').length, 1);
});
