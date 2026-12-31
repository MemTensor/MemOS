import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync, readdirSync } from 'node:fs';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { Configuration } from '../../src/config/config.ts';
import { codexProject, Store, PluginService, reply } from '../helpers/configured-service.ts';
import { Deliveries } from '../../src/storage/deliveries.ts';
import { DatabaseSync } from 'node:sqlite';
import { mkdtemp, mkdir, writeFile, appendFile, rm } from 'node:fs/promises';
import { PluginService as ProductionPluginService } from '../../src/server/service.ts';
import { installAdapter } from '../../src/adapters/installer.ts';

// cloud-connection-storage
{
  test('legacy connection migration backs up data, assigns engineering identity and preserves accepted snapshots', t => {
      const dir = mkdtempSync(join(tmpdir(), 'pm-legacy-cloud-'));
      const config = new Configuration(dir), path = join(dir, 'memory.sqlite');
      config.update({ baseUrl: 'http://localhost:9999/product', apiKey: 'fixture-key' });
      let store = new Store(path, config);
      const nativeProject = codexProject(store, '/demo', ['legacy'], 'demo');
      const project = store.bindProject('demo', '/demo', 'A', config.value.baseUrl, 'codex-cli', '', false, nativeProject);
      const session = store.registerSession({ agentType: 'codex-cli', nativeSessionId: 'legacy', cwd: '/demo' });
      store.setSpaceDomains(config.value.baseUrl, 'A', ['原领域']);
      new Deliveries(store);
      store.db.prepare('INSERT INTO batches(id,sessionId,objectId,messages,status,uploaded,attempts,createdAt) VALUES(?,?,?,?,?,?,?,?)')
          .run('legacy-batch', session.id, project.scopeId, '[{"role":"user","content":"original"}]', 'completed', 1, 1, '2020-01-01T00:00:00Z');
      store.db.prepare('INSERT INTO batch_deliveries(batchId,baseUrl,connectionId,spaceId,kind,status,attempts,taskId) VALUES(?,?,?,?,?,?,?,?)')
          .run('legacy-batch', config.value.baseUrl, store.connectionId(), 'A', 'live', 'completed', 1, 'original-task');
      const before = store.row('SELECT messages,status,uploaded,attempts FROM batches WHERE id=?', 'legacy-batch');
      store.close();
      const db = new DatabaseSync(path);
      db.exec(`DROP TRIGGER batch_connection;
ALTER TABLE bindings DROP COLUMN connectionId;
ALTER TABLE batches DROP COLUMN connectionId;
CREATE TABLE domains_old(baseUrl TEXT NOT NULL,spaceId TEXT NOT NULL,domains TEXT NOT NULL,PRIMARY KEY(baseUrl,spaceId));
INSERT INTO domains_old SELECT baseUrl,spaceId,domains FROM space_domains;
DROP TABLE space_domains; ALTER TABLE domains_old RENAME TO space_domains;
DROP TABLE create_space_boundaries;
CREATE TABLE create_space_boundaries(scopeId TEXT NOT NULL,spaceId TEXT NOT NULL,baseUrl TEXT NOT NULL,startedAfter TEXT NOT NULL,PRIMARY KEY(scopeId,spaceId,baseUrl));
CREATE TABLE delivery_old(batchId TEXT NOT NULL REFERENCES batches(id),baseUrl TEXT NOT NULL,spaceId TEXT NOT NULL,kind TEXT NOT NULL,status TEXT NOT NULL,attempts INTEGER NOT NULL DEFAULT 0,taskId TEXT,processingStatus TEXT,error TEXT,PRIMARY KEY(batchId,baseUrl,spaceId));
INSERT INTO delivery_old SELECT batchId,baseUrl,spaceId,kind,status,attempts,taskId,processingStatus,error FROM batch_deliveries;
DROP TABLE batch_deliveries; ALTER TABLE delivery_old RENAME TO batch_deliveries;`);
      db.close();
      config.update({ authMode: 'none' });
      store = new Store(path, config); new Deliveries(store);
      t.after(() => { store.close(); rmSync(dir, { recursive: true, force: true }); });
      const legacyIdentity = JSON.stringify(['engineering', config.value.baseUrl, '']);
      assert.equal(store.binding(project.scopeId)!.connectionId, legacyIdentity);
      assert.equal(store.row('SELECT connectionId FROM batch_deliveries')!.connectionId, legacyIdentity);
      assert.equal(store.row('SELECT taskId FROM batch_deliveries')!.taskId, 'original-task');
      assert.deepEqual(store.row('SELECT messages,status,uploaded,attempts FROM batches WHERE id=?', 'legacy-batch'), before);
      assert.deepEqual(store.spaceDomains(config.value.baseUrl, 'A', legacyIdentity), ['原领域']);
      assert.equal(store.spaceDomains(config.value.baseUrl, 'A'), undefined);
      assert.ok(readdirSync(dir).some(name => name.includes('before-cloud-connections')));
      assert.ok(readdirSync(dir).some(name => name.includes('before-delivery-connections')));
  });

  test('credential switches isolate stored bindings, caches and delivery queues across a restart', t => {
      const dir = mkdtempSync(join(tmpdir(), 'pm-account-isolation-'));
      const path = join(dir, 'memory.sqlite');
      let config = new Configuration(dir);
      config.update({ baseUrl: 'http://localhost/cloud', apiKey: 'fixture-account-a' });
      let store = new Store(path, config);
      let deliveries = new Deliveries(store);
      t.after(() => { store.close(); rmSync(dir, { recursive: true, force: true }); });
      const project = store.bindProject('demo', '/demo', 'A', config.value.baseUrl, 'copilot-cli');
      const session = store.registerSession({ agentType: 'copilot-cli', nativeSessionId: 'fixture-session', cwd: '/demo' });
      const identity = store.connectionId();
      store.setSpaceDomains(config.value.baseUrl, 'A', ['coding']);
      const boundAt = String(store.row('SELECT boundAt FROM bindings WHERE objectId=?', project.scopeId)!.boundAt);
      assert.equal(store.saveProjectOverview(project.scopeId, identity, 'A', boundAt, 'account A overview'), true);
      for (const [id, status] of [['pending-batch', 'pending'], ['accepted-batch', 'accepted']] as const) {
          store.db.prepare('INSERT INTO batches(id,sessionId,objectId,messages,status,createdAt) VALUES(?,?,?,?,?,?)')
              .run(id, session.id, project.scopeId, '[{"role":"user","content":"original"}]', status, new Date().toISOString());
          store.db.prepare('INSERT INTO batch_deliveries(batchId,baseUrl,connectionId,spaceId,kind,status,taskId,enqueuedAt,nextRunAt) VALUES(?,?,?,?,?,?,?,?,?)')
              .run(id, config.value.baseUrl, identity, 'A', 'live', status, status === 'accepted' ? 'task-a' : null, Date.now(), 0);
      }
      store.db.prepare('INSERT INTO batches(id,sessionId,objectId,messages,status,createdAt) VALUES(?,?,?,?,?,?)')
          .run('unqueued-batch', session.id, project.scopeId, '[{"role":"user","content":"unqueued original"}]', 'pending', new Date().toISOString());
      store.db.prepare('INSERT INTO batches(id,sessionId,objectId,messages,status,createdAt,spaceIds) VALUES(?,?,?,?,?,?,?)')
          .run('deferred-batch', session.id, project.scopeId, '[]', 'deferred', new Date().toISOString(), '[]');
      const before = store.rows('SELECT * FROM batch_deliveries ORDER BY batchId');
      const unqueued = store.row('SELECT * FROM batches WHERE id=?', 'unqueued-batch');
      const deferred = store.row('SELECT * FROM batches WHERE id=?', 'deferred-batch');
      assert.equal(deliveries.pending().length, 1);
      assert.equal(deliveries.accepted().length, 1);
      const claimed = deliveries.pending()[0]!;
      config.update({ apiKey: 'fixture-account-b' });
      deliveries.queueLive();
      assert.equal(deliveries.ready(claimed), undefined);
      assert.deepEqual(store.row('SELECT * FROM batches WHERE id=?', 'unqueued-batch'), unqueued);
      assert.deepEqual(store.row('SELECT * FROM batches WHERE id=?', 'deferred-batch'), deferred);
      assert.equal(store.memory.forSession(session), undefined);
      assert.equal(store.projectOverviewContent(project.scopeId), null);
      assert.equal(store.spaceDomains(config.value.baseUrl, 'A'), undefined);
      assert.deepEqual(deliveries.pending(), []);
      assert.deepEqual(deliveries.accepted(), []);
      assert.deepEqual(store.rows('SELECT * FROM batch_deliveries ORDER BY batchId'), before);
      store.close();
      config = new Configuration(dir);
      store = new Store(path, config);
      deliveries = new Deliveries(store);
      assert.equal(store.binding(project.scopeId)!.connectionId, identity);
      assert.equal(store.memory.forSession(session), undefined);
      assert.deepEqual(deliveries.pending(), []);
      assert.deepEqual(deliveries.accepted(), []);
      assert.deepEqual(store.rows('SELECT * FROM batch_deliveries ORDER BY batchId'), before);
  });

  test('snapshots with unknown legacy connection identity remain unavailable after restart', t => {
      const dir = mkdtempSync(join(tmpdir(), 'pm-unknown-connection-'));
      const config = new Configuration(dir), path = join(dir, 'memory.sqlite');
      config.update({ baseUrl: 'https://fixture.invalid/api/openmem/v1' });
      let store = new Store(path, config);
      const project = store.bindProject('demo', '/demo', 'A', config.value.baseUrl, 'copilot-cli');
      const session = store.registerSession({ agentType: 'copilot-cli', nativeSessionId: 'unknown', cwd: '/demo' });
      store.db.prepare('INSERT INTO batches(id,sessionId,objectId,messages,status,createdAt) VALUES(?,?,?,?,?,?)')
          .run('unknown-batch', session.id, project.scopeId, '[]', 'pending', new Date().toISOString());
      store.db.prepare("UPDATE batches SET connectionId='' WHERE id='unknown-batch'").run();
      store.close();
      store = new Store(path, config);
      t.after(() => { store.close(); rmSync(dir, { recursive: true, force: true }); });
      assert.equal(store.row("SELECT connectionId FROM batches WHERE id='unknown-batch'")!.connectionId, '');
      const deliveries = new Deliveries(store);
      deliveries.queueLive();
      assert.deepEqual(deliveries.pending(), []);
  });
}

// connection-service
{
  function deferred<T>() {
      let resolve!: (value: T) => void;
      const promise = new Promise<T>(complete => { resolve = complete; });
      return { promise, resolve };
  }

  function setup(t: TestContext) {
      const home = mkdtempSync(join(tmpdir(), 'pm-connection-service-'));
      const service = new PluginService(home, { home, codexRoots: [] });
      t.after(async () => { await service.stop(); rmSync(home, { recursive: true, force: true }); });
      service.configure({ apiKey: 'fixture-account-a' });
      const project = service.store.bindProject('Project', '/fixture/project', 'space', service.config.value.baseUrl, 'qwen-code');
      const source = { agentType: 'qwen-code', nativeSessionId: 'session', cwd: project.root, turnKey: 'turn' };
      return { service, project, source, home };
  }

  test('an upload finishing after a credential switch keeps its original receipt and is not polled with the new key', async t => {
      const { service, source } = setup(t);
      await service.event({ ...source, event: 'turn-start', records: [{ sourceId: 'user', raw: { role: 'user', content: 'Original account task', timestamp: new Date().toISOString() } }] });
      await service.event({ ...source, event: 'turn-end', records: reply('original') });
      const original = service.store.row('SELECT connectionId FROM batches')!.connectionId;
      const entered = deferred<void>();
      const response = deferred<{ success: boolean; task_id: string }>();
      const calls: string[] = [];
      service.cloud.call = async endpoint => {
          calls.push(endpoint);
          assert.equal(endpoint, 'add/message');
          entered.resolve();
          return await response.promise as any;
      };
      const sync = service.sync();
      await entered.promise;
      service.configure({ apiKey: 'fixture-account-b' });
      response.resolve({ success: true, task_id: 'account-a-task' });
      await sync;
      await service.sync();
      const delivery = service.store.row('SELECT connectionId,status,taskId FROM batch_deliveries')!;
      assert.equal(delivery.connectionId, original);
      assert.equal(delivery.status, 'accepted');
      assert.equal(delivery.taskId, 'account-a-task');
      assert.deepEqual(calls, ['add/message']);
  });
}

// agent-disconnect
{
  async function fixture(t: TestContext) {
      const home = await mkdtemp(join(tmpdir(), 'pm-disconnect-'));
      const roots = join(home, 'sessions'), root = join(home, 'project'), data = join(home, 'data');
      await mkdir(roots); await mkdir(root);
      await installAdapter('codex-cli', { home });
      let service = new ProductionPluginService(data, { home, codexRoots: [roots] });
      const uploads: unknown[] = [];
      const configure = () => {
          service.configure({ baseUrl: 'http://fixture.invalid', authMode: 'none' });
          service.cloud.call = async (endpoint, body) => {
              if (endpoint === 'add/message') { uploads.push(body); return { success: true, task_id: 'fixture-task' } as any; }
              return { topic_detail_list: [] } as any;
          };
      };
      configure();
      const nativeProject = codexProject(service.store, root, ['native']);
      const { scopeId } = service.store.bindProject('Project', root, 'space', service.config.value.baseUrl, 'codex-cli', '', false, nativeProject);
      const path = join(roots, 'rollout-native.jsonl');
      const line = (type: string, payload: unknown, timestamp: string) => JSON.stringify({ type, payload, timestamp }) + '\n';
      await writeFile(path, line('session_meta', { id: 'native', cwd: root, source: 'cli' }, new Date().toISOString()));
      async function appendTurn(key: string) {
          const timestamp = new Date().toISOString();
          await appendFile(path, line('event_msg', { type: 'task_started', turn_id: key }, timestamp)
              + line('response_item', { type: 'message', id: key + '-user', role: 'user', content: key + ' question' }, timestamp)
              + line('response_item', { type: 'message', id: key + '-assistant', role: 'assistant', phase: 'final_answer', content: key + ' answer' }, timestamp)
              + line('event_msg', { type: 'task_complete', turn_id: key }, timestamp));
      }
      t.after(async () => { await service.stop(); await rm(home, { recursive: true, force: true }); });
      return { home, scopeId, appendTurn, uploads,
          get service() { return service; },
          async reopen() { await service.stop(); service = new ProductionPluginService(data, { home, codexRoots: [roots] }); configure(); },
      };
  }

  test('reinstall opens a fresh capture window and does not upload messages written while disconnected', async t => {
      const f = await fixture(t);
      const originalBinding = f.service.store.row('SELECT objectId,spaceId,baseUrl,status,boundAt,connectionId FROM bindings WHERE objectId=?', f.scopeId);
      await f.appendTurn('before');
      await f.service['capture']();
      t.mock.timers.enable({ apis: ['Date'], now: Date.now() + 1000 });
      await f.service.changeAdapter('codex-cli', true);
      assert.deepEqual(f.service.store.row('SELECT objectId,spaceId,baseUrl,status,boundAt,connectionId FROM bindings WHERE objectId=?', f.scopeId), originalBinding);
      t.mock.timers.tick(1000);
      await f.appendTurn('gap');
      await f.service['capture']();
      t.mock.timers.tick(1000);
      await installAdapter('codex-cli', { home: f.home });
      await f.service['capture']();
      const restored = f.service.bindingState().find(scope => scope.id === f.scopeId);
      assert.equal(restored?.configured, true);
      assert.equal(restored?.active, true);
      assert.deepEqual(restored?.spaceIds, ['space']);
      assert.deepEqual(f.service.store.row('SELECT objectId,spaceId,baseUrl,status,boundAt,connectionId FROM bindings WHERE objectId=?', f.scopeId), originalBinding);
      t.mock.timers.tick(1000);
      await f.appendTurn('resumed');
      await f.service.codex.flush(true);
      await f.service.sync();
      const local = JSON.stringify(f.service.store.rows('SELECT message FROM traces'));
      const uploaded = JSON.stringify(f.uploads);
      assert.doesNotMatch(local, /gap question|gap answer/);
      assert.doesNotMatch(uploaded, /gap question|gap answer/);
      assert.match(uploaded, /resumed question/);
      assert.match(uploaded, /resumed answer/);
  });
}
