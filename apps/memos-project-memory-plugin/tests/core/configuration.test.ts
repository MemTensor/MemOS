import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { Configuration, connectionIdentity, UserIdConfirmationRequired } from '../../src/config/config.ts';
import { CloudClient } from '../../src/cloud/client.ts';
import { PersonalCloud } from '../../src/cloud/personal.ts';
import { createServer } from 'node:http';
import { once } from 'node:events';

// config
{
  test('history windows use the binding instant, local calendar time, and a clamped natural-month end', t => {
      const directory = mkdtempSync(join(tmpdir(), 'pm-auto-history-window-'));
      t.after(() => rmSync(directory, { recursive: true, force: true }));
      const config = new Configuration(directory);
      const instant = (year: number, month: number, day: number) => new Date(year, month - 1, day, 19, 30, 20, 123).toISOString();
      const boundAt = instant(2024, 5, 31);
      assert.deepEqual(config.historyWindow(boundAt), { from: instant(2024, 5, 24), cutoff: boundAt, limit: 1_000 });
      config.update({ historyLookback: { count: 3, unit: 'months' }, historyTurnLimit: 1 });
      assert.deepEqual(config.historyWindow(boundAt), { from: instant(2024, 2, 29), cutoff: boundAt, limit: 1 });
      assert.equal(config.historyWindow(instant(2025, 3, 31)).from, instant(2024, 12, 31));
      config.update({ historyLookback: { count: 92, unit: 'days' } });
      assert.equal(config.historyWindow(instant(2025, 5, 31)).from, instant(2025, 2, 28));
      assert.equal(config.historyWindow(instant(2025, 5, 1)).from, instant(2025, 2, 1));
      assert.equal(config.historyWindow(instant(2025, 8, 31)).from, instant(2025, 5, 31));
  });
}

// personal-config
{
  function fixture(t: { after(fn: () => void): void }) {
      const root = mkdtempSync(join(tmpdir(), 'pm-personal-config-'));
      t.after(() => rmSync(root, { recursive: true, force: true }));
      return { root, directory: join(root, 'plugin'), home: join(root, 'home') };
  }

  test('new configurations default to the MemOS Cloud API', t => {
      const { directory, home } = fixture(t);
      const config = new Configuration(directory, { env: {}, home });
      assert.equal(config.public().baseUrl, 'https://memos.memtensor.cn/api/openmem/v1');
      assert.equal(config.public().keyConfigured, false);
  });

  test('changing the single user ID requires confirmation and preserves the connection across restart', t => {
      const { directory, home } = fixture(t);
      const config = new Configuration(directory, { env: {}, home });
      const connection = connectionIdentity(config.value);
      const name = 'Ab-_' + '1'.repeat(16);
      let confirmation: string | undefined;
      assert.throws(() => config.update({ userId: name }), (error: unknown) => {
          if (!(error instanceof UserIdConfirmationRequired)) return false;
          confirmation = error.change.confirmationToken;
          return /personal memories.*can no longer be retrieved/i.test(error.message);
      });
      assert.equal(config.value.userId, 'memos-cli');
      for (const invalid of ['', 'a b', '中文', 'a/b', name + 'x', null, 42])
          assert.throws(() => config.update({ userId: invalid as string }), /user ID/i);
      config.update({ userId: name, confirmUserIdChange: confirmation });
      const reload = new Configuration(directory, { env: {}, home });
      assert.equal(reload.public().userId, name);
      assert.equal(connectionIdentity(reload.value), connection);
      assert.throws(() => reload.update({ userId: 'memos-cli', confirmUserIdChange: confirmation }), /personal memories/i);
  });

  test('upgrade discards the separate upload label without changing the active user ID', t => {
      const { directory, home } = fixture(t);
      const config = new Configuration(directory, { env: {}, home });
      writeFileSync(config.path, JSON.stringify({ ...config.value, uploadUserId: 'old-upload-label' }));
      const reloaded = new Configuration(directory, { env: {}, home });
      assert.equal(reloaded.public().userId, 'memos-cli');
      assert.equal(Object.hasOwn(JSON.parse(readFileSync(config.path, 'utf8')), 'uploadUserId'), false);
  });

  test('old cloud CLI scalar configuration migrates without overriding an existing plugin key', t => {
      const { directory, home } = fixture(t);
      mkdirSync(join(home, '.memos'), { recursive: true });
      writeFileSync(join(home, '.memos', 'config.yaml'), `platform:\n  api_key: 'legacy-key'\n  base_url: https://legacy.example/api/openmem/v1\ndefaults:\n  user_id: old-user\n  conversation_id: saved-conversation\n  agent_id: null\n  app_id: "app\\nvalue"\n  multi_view_enabled: true\n`);
      const config = new Configuration(directory, { env: {}, home });
      assert.equal(config.value.apiKey, 'legacy-key');
      assert.equal(config.value.baseUrl, 'https://memos.example.invalid/api/openmem/v1');
      assert.equal(config.value.userId, 'memos-cli');
      assert.equal(config.value.personalDefaults?.conversation_id, 'saved-conversation');
      assert.equal(config.value.personalDefaults?.multi_view_enabled, true);
      config.update({ apiKey: 'plugin-key', baseUrl: 'https://plugin.example' });
      const reload = new Configuration(directory, { env: {}, home });
      assert.equal(reload.value.apiKey, 'plugin-key');
      assert.equal(reload.value.baseUrl, 'https://plugin.example');
      reload.update({ apiKey: '' });
      assert.equal(new Configuration(directory, { env: {}, home }).value.apiKey, '');
  });

  test('user normalization retains a durable pair of connection identities until storage migration succeeds', t => {
      const { directory, home } = fixture(t);
      mkdirSync(directory, { recursive: true });
      writeFileSync(join(directory, 'config.json'), JSON.stringify({ userId: 'old-user', installationId: 'installation',
          baseUrl: 'https://project.example', apiMode: 'engineering', authMode: 'token', apiKey: 'saved-key', paused: false }));
      const config = new Configuration(directory, { env: { MEMOS_API_KEY: 'other-key' }, home });
      assert.equal(config.value.userId, 'memos-cli');
      assert.ok(config.previousConnectionIdentity);
      assert.ok(config.migratedConnectionIdentity);
      assert.notEqual(config.previousConnectionIdentity, config.migratedConnectionIdentity);
      assert.notEqual(config.migratedConnectionIdentity, connectionIdentity(config.value));
      assert.ok(!JSON.stringify(config.public()).includes('previousConnectionIdentity'));
      const interrupted = new Configuration(directory, { env: {}, home });
      assert.equal(interrupted.previousConnectionIdentity, config.previousConnectionIdentity);
      assert.equal(interrupted.migratedConnectionIdentity, connectionIdentity(interrupted.value));
      interrupted.completeIdentityMigration();
      assert.equal(new Configuration(directory, { env: {}, home }).previousConnectionIdentity, undefined);
  });

  test('invalid service addresses fail before replacing persisted configuration', t => {
      const { directory, home } = fixture(t);
      const config = new Configuration(directory, { env: {}, home });
      const before = readFileSync(config.path, 'utf8');
      for (const baseUrl of ['file:///tmp/cloud', 'https://user:secret@example.com', 'https://example.com?api_key=secret'])
          assert.throws(() => config.update({ baseUrl }));
      assert.equal(readFileSync(config.path, 'utf8'), before);
      assert.throws(() => new Configuration(directory, { env: { MEMOS_BASE_URL: 'file:///tmp' }, home }));
  });
}

// unified-cloud-config
{
  test('old split configuration is retired while preserving the shared Key and user settings', t => {
      const directory = mkdtempSync(join(tmpdir(), 'pm-unified-upgrade-'));
      t.after(() => rmSync(directory, { recursive: true, force: true }));
      writeFileSync(join(directory, 'config.json'), JSON.stringify({ userId: 'memos-cli', installationId: 'fixture',
          baseUrl: 'https://legacy-project.example.invalid/product', personalBaseUrl: 'https://legacy-personal.example.invalid/api/openmem/v1',
          apiMode: 'algorithm', authMode: 'token', apiKey: 'retained-key', paused: true }));
      const config = new Configuration(directory, { home: directory, env: {} });
      assert.equal(config.value.baseUrl, 'https://memos.example.invalid/api/openmem/v1');
      assert.equal(Object.hasOwn(config.value, 'apiMode'), false);
      assert.equal(config.value.apiKey, 'retained-key');
      assert.equal(Object.hasOwn(config.public(), 'paused'), false);
      assert.equal(config.value.uploadPauses?.[0]?.start, 0);
      assert.ok(Number.isFinite(config.value.uploadPauses?.[0]?.end));
      assert.equal(Object.hasOwn(config.public(), 'personalBaseUrl'), false);
      assert.equal(Object.hasOwn(JSON.parse(readFileSync(config.path, 'utf8')), 'personalBaseUrl'), false);
  });

  test('old upload pauses are closed at upgrade and remain closed after another restart', t => {
      const directory = mkdtempSync(join(tmpdir(), 'pm-upload-pause-upgrade-'));
      t.after(() => rmSync(directory, { recursive: true, force: true }));
      const options = { home: directory, env: {} };
      const original = new Configuration(directory, options);
      writeFileSync(original.path, JSON.stringify({ ...original.value, paused: true,
          uploadPauses: [{ start: 10, end: 20 }, { start: 30 }] }));
      t.mock.timers.enable({ apis: ['Date'], now: 100 });
      const upgraded = new Configuration(directory, options);
      assert.deepEqual(upgraded.value.uploadPauses, [{ start: 10, end: 20 }, { start: 30, end: 100 }]);
      assert.equal(Object.hasOwn(upgraded.public(), 'paused'), false);
      assert.equal(Object.hasOwn(JSON.parse(readFileSync(upgraded.path, 'utf8')), 'paused'), false);
      t.mock.timers.tick(100);
      assert.deepEqual(new Configuration(directory, options).value.uploadPauses, upgraded.value.uploadPauses);
  });

  test('project search, personal search and cloud Space listing use exactly the same environment endpoint and Key', async t => {
      const directory = mkdtempSync(join(tmpdir(), 'pm-unified-wire-'));
      const calls: { path: string; authorization?: string; body: Record<string, unknown> }[] = [];
      const server = createServer(async (req, res) => {
          let raw = ''; for await (const part of req) raw += part;
          const body = JSON.parse(raw || '{}');
          calls.push({ path: req.url!, authorization: req.headers.authorization, body });
          res.setHeader('Content-Type', 'application/json');
          res.end(JSON.stringify({ code: 0, data: body.space_ids ? { project_detail_list: { topics: [], decisions: [], experiences: [], timelines: [], episodes: [], messages: [] } }
              : req.url?.endsWith('/list/space') ? { list: [] } : { memory_detail_list: [] } }));
      });
      server.listen(0, '127.0.0.1'); await once(server, 'listening');
      const address = server.address(); assert.ok(address && typeof address !== 'string');
      const config = new Configuration(directory, { home: directory, env: {
          MEMOS_BASE_URL: `http://127.0.0.1:${address.port}/api`, MEMOS_API_PREFIX: '/openmem/v1', MEMOS_API_KEY: 'fixture-shared-key',
      } });
      const project = new CloudClient(config), personal = new PersonalCloud(config);
      t.after(async () => {
          project.close(); personal.close(); await new Promise<void>(resolve => server.close(() => resolve()));
          rmSync(directory, { recursive: true, force: true });
      });
      await project.call('search/memory', { user_id: 'memos-cli', conversation_id: 'project-session', query: 'project', space_ids: ['S'], include_memory_view: ['project'] });
      assert.equal((await personal.execute('search', { query: 'personal', conversation_id: 'personal-session' })).ok, true);
      assert.equal((await personal.execute('space list', {})).ok, true);
      assert.deepEqual(calls.map(call => call.path), ['/api/openmem/v1/search/memory', '/api/openmem/v1/search/memory', '/api/openmem/v1/list/space']);
      assert.ok(calls.every(call => call.authorization === 'Token fixture-shared-key'));
      assert.deepEqual(calls[0].body.space_ids, ['S']);
      assert.equal(Object.hasOwn(calls[1].body, 'space_ids'), false);
  });
}
