import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { DatabaseSync } from 'node:sqlite';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { accountSpaces, codexProject, PluginService, Store, reply, seedLegacyBatch } from '../helpers/configured-service.ts';
import { mkdtemp, mkdir, writeFile, rm } from 'node:fs/promises';
import { Deliveries } from '../../src/storage/deliveries.ts';
import { Configuration } from '../../src/config/config.ts';

// deliveries
{
  function setup(t: TestContext) {
      const dir = mkdtempSync(join(tmpdir(), 'pm-deliveries-'));
      const service = new PluginService(dir, { codexRoots: [] });
      t.after(() => { service.close(); rmSync(dir, { recursive: true, force: true }); });
      service.configure({ apiKey: 'fixture-key', paused: false });
      for (const spaceId of ['A', 'B', 'C']) service.store.setSpaceDomains(service.config.value.baseUrl, spaceId, ['编程']);
      const project = service.store.bindProject('Project', '/project', 'A', service.config.value.baseUrl, 'claude-code');
      service.store.db.prepare('UPDATE agent_capture_periods SET startedAt=?').run('2026-01-01T00:00:00.000Z');
      service.store.db.prepare('UPDATE capture_windows SET startedAt=? WHERE scopeId=?').run('2026-01-01T00:00:00.000Z', project.scopeId);
      service.store.db.prepare('UPDATE bindings SET boundAt=? WHERE objectId=?').run('2026-01-01T00:00:00.000Z', project.scopeId);
      const uploads: { user_id: string; space_ids: string[]; messages: { content: string }[] }[] = [];
      service.cloud.call = async (path: string, input: any) => {
          if (path === 'get/memory') return { topic_detail_list: [] } as any;
          if (path === 'get/status') return { status: 'completed', memory_views: { project: { memory_ids: [] } } } as any;
          assert.equal(path, 'add/message'); uploads.push(input);
          return { success: true, task_id: `task-${uploads.length}`, status: 'running' } as any;
      };
      const record = async (id: string, timestamp: string) => {
          const event = { agentType: 'claude-code', nativeSessionId: 'session', cwd: '/project', turnKey: id };
          const context = await service.event({ ...event, event: 'turn-start', records: [{ sourceId: id, raw: { role: 'user', content: id, timestamp } }] });
          await service.event({ ...event, event: 'turn-end', records: reply(id,timestamp) });
          return { nativeSessionId: 'session', sourceId: id, context };
      };
      return { service, project, uploads, record };
  }

  test('a rollback holds B without starving A or consuming retries and a fresh grant resumes B', async t => {
      const { service, project, uploads, record } = setup(t);
      service.store.bind(project.scopeId, 'B', service.config.value.baseUrl);
      t.mock.timers.enable({ apis: ['Date'], now: Date.now() + 100 });
      await record('held', new Date().toISOString());
      service.deliveries.queueLive();
      service.store.db.exec("CREATE TRIGGER fail_delete BEFORE DELETE ON bindings BEGIN SELECT RAISE(ABORT,'fixture'); END");
      accountSpaces(service, 'A');
      assert.equal((await service.spaceAccess.refresh()).ok, false);
      await service.sync();
      assert.deepEqual(uploads.map(upload => upload.space_ids), [['A']]);
      assert.equal(service.store.row("SELECT attempts FROM batch_deliveries WHERE spaceId='B'")?.attempts, 0);
      assert.equal(service.deliveries.nextPending(), undefined);
      assert.ok((service.deliveries.nextRun() ?? Infinity) > Date.now());
      service.store.db.exec('DROP TRIGGER fail_delete');
      accountSpaces(service, 'A','B');
      assert.equal((await service.spaceAccess.refresh()).ok, true);
      await service.sync();
      assert.deepEqual(uploads.map(upload => upload.space_ids), [['A'], ['B']]);
  });

  test('cloud revocation cancels a queued delivery to B while the same round still reaches A', async t => {
      const { service, project, uploads, record } = setup(t);
      service.store.bind(project.scopeId, 'B', service.config.value.baseUrl);
      t.mock.timers.enable({ apis: ['Date'], now: Date.now() + 100 });
      await record('queued-before-revoke', new Date().toISOString());
      service.deliveries.queueLive();
      assert.deepEqual(service.deliveries.pending().map(row => row.spaceId).sort(), ['A', 'B']);
      accountSpaces(service, 'A');
      assert.ok((await service.spaceAccess.refresh()).ok);
      assert.equal(service.store.row("SELECT status FROM batch_deliveries WHERE spaceId='B'")?.status, 'cancelled');
      await service.sync();
      assert.deepEqual(uploads.map(upload => upload.space_ids), [['A']]);
      assert.equal(service.store.row("SELECT status FROM batch_deliveries WHERE spaceId='A'")?.status, 'accepted');
  });

  test('failed history target retries without resending successful Space or silently expanding to a new Space', async t => {
      t.mock.timers.enable({ apis: ['Date'], now: Date.now() });
      const { service, project, uploads, record } = setup(t);
      service.configure({ uploadUserId: 'Alice' });
      await record('already-owned', '2026-02-01T00:00:00.000Z');
      await service.sync();
      service.store.db.prepare("UPDATE bindings SET boundAt=? WHERE objectId=?").run('2026-03-01T00:00:00.000Z',project.scopeId);
      const item = await record('unassigned', '2026-02-02T00:00:00.000Z');
      service.store.bind(project.scopeId, 'B', service.config.value.baseUrl);
      const call = service.cloud.call;
      let failed = 0;
      service.cloud.call = async (path, input: any) => {
          if (path === 'add/message' && input.space_ids[0] === 'B') { failed++; throw new Error('offline'); }
          return call(path, input);
      };
      for (const space of ['B', 'A']) [...service.deliveries.sessionHistoryBatches(project.scopeId, space, 'session', [item])];
      await service.sync(); assert.equal(failed, 1);
      assert.equal(service.store.row("SELECT COUNT(*) n FROM batch_deliveries WHERE spaceId='A' AND status='accepted'")?.n, 1);
      const queued = service.store.row("SELECT * FROM batch_deliveries WHERE spaceId='B'")!;
      assert.equal(queued.status, 'pending');
      assert.match(String(queued.error), /offline/);
      assert.ok(Number(queued.nextRunAt) > Date.now());
      await service.sync(); assert.equal(failed, 1);
      // A duplicate enqueue preserves the existing attempt and its retry deadline.
      for (const space of ['B', 'A']) [...service.deliveries.sessionHistoryBatches(project.scopeId, space, 'session', [item])];
      assert.deepEqual(service.store.rows("SELECT * FROM batch_deliveries WHERE spaceId='B'"), [queued]);
      service.configure({ uploadUserId: 'Bob' });
      service.cloud.call = call;
      service.store.bind(project.scopeId, 'C', service.config.value.baseUrl);
      t.mock.timers.tick(Number(queued.nextRunAt) - Date.now() - 1);
      await service.sync(); assert.equal(uploads.length, 1);
      t.mock.timers.tick(1);
      await service.sync();
      assert.deepEqual(uploads.map(upload => upload.space_ids), [['A'], ['B']]);
      assert.deepEqual(uploads.map(upload => upload.user_id), ['Alice', 'Alice']);
      assert.equal(service.store.row("SELECT COUNT(*) n FROM batch_deliveries WHERE spaceId='B' AND status='accepted'")?.n, 1);
      assert.equal(service.store.row("SELECT COUNT(*) n FROM batch_deliveries WHERE spaceId='C'")?.n, 0);
  });

  test('live claims recheck the whole turn when late evidence overlaps a pause, even across multiple pauses', async t => {
      const { service, project, uploads, record } = setup(t);
      t.mock.timers.enable({ apis: ['Date'], now: Date.now() + 100 });
      const item = await record('queued', new Date().toISOString());
      service.deliveries.queueLive();
      const [queued] = service.deliveries.pending();
      assert.ok(queued);
      t.mock.timers.tick(100);
      service.configure({ paused: true });
      const lateTime = new Date().toISOString();
      t.mock.timers.tick(100);
      service.configure({ paused: false });
      t.mock.timers.tick(100);
      service.configure({ paused: true });
      t.mock.timers.tick(100);
      service.configure({ paused: false });
      service.store.capture(item.context.sessionId, [{ sourceId: 'late', nativeTurnId: 'queued',
          raw: { timestamp: lateTime, role: 'assistant', content: 'late answer' } }]);
      assert.equal(service.deliveries.ready(queued), undefined);
      await service.sync();
      assert.equal(uploads.length, 0);
      assert.equal(service.store.row('SELECT COUNT(*) n FROM traces')?.n, 3);
      assert.equal(service.store.row("SELECT status FROM batch_deliveries WHERE batchId=?", queued.batchId)?.status, 'cancelled');
  });
}

// acceptance-only
{
  function fixture(t: TestContext) {
      const home = mkdtempSync(join(tmpdir(), 'pm-acceptance-only-'));
      let service = new PluginService(home, { home, codexRoots: [] });
      t.after(() => { service.close(); rmSync(home, { recursive: true, force: true }); });
      service.configure({ apiKey: 'fixture' });
      const project = service.store.bindProject('Project', '/project', 'space', service.config.value.baseUrl, 'qwen-code');
      const session = service.store.registerSession({ agentType: 'qwen-code', nativeSessionId: 'native', cwd: '/project' });
      const calls: string[] = [];
      const mockCloud = () => {
          service.cloud.call = async <T>(endpoint: string): Promise<T> => {
              calls.push(endpoint);
              if (endpoint === 'get/status') throw new Error('Automatic extraction status queries are forbidden');
              assert.equal(endpoint, 'add/message');
              return { success: true, task_id: 'accepted-task', status: 'running' } as T;
          };
      };
      mockCloud();
      service.store.startTurn(session.id, 'turn');
      service.store.capture(session.id, [{ sourceId: 'message', raw: { role: 'user', content: '完整正文', timestamp: new Date(Date.now() + 1000).toISOString() } }]);
      seedLegacyBatch(service.store, session.id, 'turn');
      return { home, get service() { return service; }, project, calls,
          reopen() { service.close(); service = new PluginService(home, { home, codexRoots: [] }); mockCloud(); } };
  }

  for (const [reason,details] of [
      ['transport_failed',{uncertain:false}],
      ['cloud_rejected',{httpStatus:400,businessCode:40014}],
      ['rate_limited',{httpStatus:429}],
      ['acceptance_unknown',{uncertain:true}],
  ] as const) test('upload diagnostics describe the destination and omit payloads on '+reason,async t=>{
      const {service}=fixture(t);
      service.cloud.call=async ()=>{throw Object.assign(new Error('secret server details'),details);};
      await service.sync();
      const rows=service.store.rows("SELECT message FROM diagnostics WHERE message LIKE '%upload_target%'");
      const event=rows.map(row=>JSON.parse(String(row.message))).find(row=>row.reason===reason);
      assert.ok(event?.batchId && event.sessionId);
      assert.deepEqual(event.spaceIds,['space']);
      assert.deepEqual(event.currentSpaceIds,['space']);
      assert.equal(event.cwd,'/project');
      assert.equal(event.agentType,'qwen-code');
      assert.equal(event.attempts,1);
      assert.doesNotMatch(JSON.stringify(rows),/secret server details|完整正文|fixture/);
  });

  for (const release of ['after-write-error', 'next-sync', 'after-stop'] as const)
      test('a locked acceptance write never replays the cloud request: '+release, async t => {
          t.mock.timers.enable({ apis: ['Date'], now: Date.now() });
          const f = fixture(t);
          const writer = new DatabaseSync(join(f.home, 'memory.sqlite'));
          t.after(() => writer.close());
          const call = f.service.cloud.call.bind(f.service.cloud);
          f.service.cloud.call = async <T>(endpoint: string) => {
              const result = await call<T>(endpoint, {});
              if (f.calls.length === 1) writer.exec('BEGIN IMMEDIATE');
              return result;
          };
          // Release exactly between the failed local write and the old transport catch.
          const update = f.service.deliveries.update.bind(f.service.deliveries);
          let conflicts = 0;
          t.mock.method(f.service.deliveries, 'update', (row: any, values: any) => {
              try { update(row, values); }
              catch (error: any) {
                  if (values.status === 'accepted' && error.errcode === 5) {
                      conflicts++;
                      if (release === 'after-write-error') writer.exec('ROLLBACK');
                  }
                  throw error;
              }
          });
          await f.service.sync();
          assert.ok(conflicts > 0);
          if (release !== 'after-write-error') {
              const row = f.service.store.row('SELECT * FROM batch_deliveries')!;
              assert.equal(row.status, 'sending');
              assert.equal(row.acceptanceUnknown, 1);
              if (release === 'after-stop') await f.service.stop();
              writer.exec('ROLLBACK');
              if (release === 'after-stop') f.reopen();
          }
          t.mock.timers.tick(6000);
          await f.service.sync();
          f.reopen();
          await f.service.sync();
          assert.deepEqual(f.calls, ['add/message']);
          const receipt = f.service.store.row('SELECT * FROM batch_deliveries')!;
          const batch = f.service.store.row('SELECT * FROM batches')!;
          assert.equal(receipt.attempts, 1);
          assert.equal(receipt.status, release === 'after-stop' ? 'blocked' : 'accepted');
          assert.equal(receipt.acceptanceUnknown, release === 'after-stop' ? 1 : 0);
          assert.equal(receipt.taskId, release === 'after-stop' ? null : 'accepted-task');
          assert.equal(batch.status, receipt.status);
          assert.equal(batch.taskId, receipt.taskId);
      });

  test('a failed aggregate write rolls back the delivery inside an outer savepoint', t => {
      const { service } = fixture(t);
      service.deliveries.queueLive();
      const delivery = service.deliveries.nextPending()!;
      const { db } = service.store;
      db.exec("CREATE TEMP TRIGGER reject_parent BEFORE UPDATE OF status ON batches WHEN NEW.status='accepted' BEGIN SELECT RAISE(ABORT,'parent failure'); END");
      db.exec('SAVEPOINT outer_review');
      service.deliveries.update(delivery, { status: 'sending', attempts: 1 });
      assert.throws(() => service.deliveries.update(delivery, { status: 'accepted', taskId: 'ack' }), /parent failure/);
      const row = service.store.row('SELECT * FROM batch_deliveries')!;
      assert.equal(row.status, 'sending');
      assert.equal(row.taskId, null);
      assert.equal(row.acceptanceUnknown, 1);
      db.exec('ROLLBACK TO outer_review; RELEASE outer_review');
      assert.equal(service.deliveries.nextPending()?.attempts, 0);
  });

  test('a failed claim cannot send or leave a partial attempt', async t => {
      const f = fixture(t);
      f.service.deliveries.queueLive();
      const { db } = f.service.store;
      db.exec("CREATE TEMP TRIGGER reject_claim BEFORE UPDATE OF attempts ON batches WHEN NEW.attempts=1 BEGIN SELECT RAISE(ABORT,'claim failure'); END");
      await assert.rejects(f.service.sync(), /claim failure/);
      assert.deepEqual(f.calls, []);
      assert.equal(f.service.deliveries.nextPending()?.attempts, 0);
      db.exec('DROP TRIGGER reject_claim');
      await f.service.sync();
      assert.deepEqual(f.calls, ['add/message']);
  });

  test('a local receipt constraint failure stops replay and leaves a reviewable attempt', async t => {
      const f = fixture(t);
      const { db } = f.service.store;
      db.exec("CREATE TEMP TRIGGER reject_receipt BEFORE UPDATE OF status ON batches WHEN NEW.status='accepted' BEGIN SELECT RAISE(ABORT,'receipt failure'); END");
      await f.service.sync();
      db.exec('DROP TRIGGER reject_receipt');
      assert.equal(f.service.deliveries.reviewCount(), 1);
      f.reopen();
      await f.service.sync();
      assert.deepEqual(f.calls, ['add/message']);
      assert.equal(f.service.store.row('SELECT status FROM batches')?.status, 'blocked');
  });

  test('the scheduler flushes a delayed receipt while uploads are paused without another send', async t => {
      const f = fixture(t);
      const writer = new DatabaseSync(join(f.home, 'memory.sqlite'));
      t.after(() => writer.close());
      accountSpaces(f.service, 'space');
      f.service.cloud.call = async <T>(endpoint: string) => {
          f.calls.push(endpoint);
          writer.exec('BEGIN IMMEDIATE');
          return { success: true, task_id: 'late-task' } as T;
      };
      f.service.start();
      try {
          await t.waitFor(() => assert.ok(writer.isTransaction), { timeout: 5000 });
          // Wait until bounded local retries have finished, leaving only the timer.
          await t.waitFor(() => assert.equal(f.service.runtimeHealth().upload, 'idle'), { timeout: 5000 });
          assert.equal(f.service.store.row('SELECT status FROM batch_deliveries')!.status, 'sending');
          writer.exec('ROLLBACK');
          f.service.configure({ paused: true });
          await t.waitFor(() => assert.equal(f.service.store.row('SELECT taskId FROM batch_deliveries')!.taskId, 'late-task'), { timeout: 5000 });
          assert.deepEqual(f.calls, ['add/message']);
      } finally {
          if (writer.isTransaction) writer.exec('ROLLBACK');
          await f.service.stop();
      }
  });

  test('a network failure with a locked diagnostics database stays uncertain after recovery', async t => {
      const f = fixture(t);
      const writer = new DatabaseSync(join(f.home, 'memory.sqlite'));
      t.after(() => writer.close());
      f.service.cloud.call = async endpoint => {
          f.calls.push(endpoint);
          writer.exec('BEGIN IMMEDIATE');
          throw Object.assign(new Error('response lost'), { uncertain: true });
      };
      await f.service.sync();
      writer.exec('ROLLBACK');
      await f.service.sync();
      assert.equal(f.service.deliveries.reviewCount(), 1);
      f.reopen();
      await f.service.sync();
      assert.deepEqual(f.calls, ['add/message']);
  });

  test('successful acceptance is terminal locally, releases queue capacity and does not query extraction status', async t => {
      const f = fixture(t);
      await f.service.sync();
      const receipt = f.service.store.row('SELECT * FROM batch_deliveries')!;
      assert.equal(receipt.status, 'accepted');
      assert.equal(receipt.taskId, 'accepted-task');
      assert.equal(receipt.processingStatus, null);
      assert.equal(receipt.acceptanceUnknown, 0);
      assert.deepEqual(f.calls, ['add/message']);
      assert.deepEqual(f.service.deliveries.queueUsage(), { targets: 0, bytes: 0 });
      assert.equal(f.service.deliveries.nextRun(), undefined);
      assert.equal(f.service.deliveries.nextPending(), undefined);
      await f.service.sync();
      f.reopen(); await f.service.sync();
      assert.deepEqual(f.calls, ['add/message']);
  });

  test('missing receipts and unknown acceptance remain protected under the acceptance-only policy', async t => {
      const f = fixture(t); f.service.deliveries.queueLive();
      const receipt = f.service.store.row('SELECT * FROM batch_deliveries')!;
      f.service.deliveries.update(receipt, { status: 'sending', attempts: 1 });
      f.service.deliveries.update(receipt, { status: 'blocked', error: 'unknown' });
      const before = f.service.store.rows('SELECT * FROM batch_deliveries');
      f.reopen(); await f.service.sync();
      assert.deepEqual(f.service.store.rows('SELECT * FROM batch_deliveries'), before);
      assert.deepEqual(f.calls, []);
  });
}

// processing-retry
{
  async function fixture(t: TestContext) {
      t.mock.timers.enable({ apis: ['Date'], now: Date.now() });
      const home = await mkdtemp(join(tmpdir(), 'pm-processing-retry-'));
      const roots = join(home, 'sources'), root = join(home, 'project'), data = join(home, 'data');
      await mkdir(roots); await mkdir(root);
      const historicalTime = new Date(Date.now() - 86400000).toISOString();
      for (const id of ['A', 'B']) {
          const rows = [
              { type: 'session_meta', payload: { id, cwd: root, source: 'cli' } },
              { type: 'event_msg', payload: { type: 'task_started', turn_id: id } },
              { type: 'response_item', payload: { type: 'message', id: id+'u', role: 'user', content: id+'-user' } },
              { type: 'response_item', payload: { type: 'message', id: id+'a', role: 'assistant', phase: 'final_answer', content: id+'-assistant' } },
              { type: 'event_msg', payload: { type: 'task_complete', turn_id: id } },
          ];
          await writeFile(join(roots, 'rollout-'+id+'.jsonl'), rows.map(row => JSON.stringify({ timestamp: historicalTime, ...row })).join('\n')+'\n');
      }
      let service = new PluginService(data, { home, codexRoots: [roots] });
      t.after(async () => { await service.stop(); await rm(home, { recursive: true, force: true }); });
      service.configure({ apiKey: 'fixture-key' });
      const uploads: any[] = [], polls: string[] = [];
      let pauseNext = false;
      let status: (taskId: string) => Promise<any> = async () => ({ status: 'completed' });
      const cloud = async (endpoint: string, input: any): Promise<any> => {
          if (endpoint === 'get/memory') return { topic_detail_list: [] };
          if (endpoint === 'add/message') { uploads.push(input); if (pauseNext) {pauseNext=false;service.configure({paused:true});} return { success: true, task_id: 'task-'+uploads.length, status: 'running' }; }
          if (endpoint === 'get/status') { polls.push(input.task_id); return status(input.task_id); }
          throw new Error('unexpected '+endpoint);
      };
      service.cloud.call = cloud; accountSpaces(service, 'one');
      const { id: hostProjectId } = codexProject(service.store, root, ['A', 'B', 'live']);
      return { get service() { return service; }, root, uploads, polls,
          pauseAfterNextUpload() { pauseNext = true; },
          setStatus(next: typeof status) { status = next; },
          bind: () => service.bindProject({ hostProjectId, agentType: 'codex-cli', spaceId: 'one' }),
          async reopen() { await service.stop(); service = new PluginService(data, { home, codexRoots: [roots] }); service.cloud.call = cloud; accountSpaces(service, 'one'); },
          live(agentType = 'codex-cli') {
              const session = service.store.registerSession({ agentType, nativeSessionId: 'live', cwd: root });
              service.store.startTurn(session.id, 'live-turn');
              service.store.capture(session.id, [{ sourceId: 'live-message', raw: { timestamp: new Date().toISOString(), role: 'user', content: 'live-message' } }]);
              seedLegacyBatch(service.store, session.id, 'live-turn');
          },
      };
  }

  test('an uncertain history batch does not block the next session after restart', async t => {
      const f=await fixture(t);
      await f.bind();
      f.service.cloud.call=async () => {
          f.service.configure({paused:true});
          throw Object.assign(new Error('limit'),{businessCode:40305});
      };
      await f.service.sync();
      assert.equal(f.service.store.row('SELECT status FROM batch_deliveries')?.status,'blocked');
      f.service.store.db.exec("UPDATE auto_history_jobs SET phase='failed',error='legacy failure'");
      await f.reopen();
      f.service.configure({paused:false});
      await f.service.sync();
      assert.equal(f.uploads.length,1);
      assert.equal(f.service.store.row('SELECT phase FROM auto_history_jobs')?.phase,'done');
      assert.equal(f.service.store.row("SELECT COUNT(*) n FROM batch_deliveries WHERE status='blocked'")?.n,1);
  });

  test('settling a known receipt needs no queue capacity but cannot clear an uncertain acceptance', async t => {
      const f=await fixture(t);await f.bind();f.pauseAfterNextUpload();await f.service.sync();
      const first=f.service.store.row('SELECT * FROM batch_deliveries')!;
      f.service.deliveries.update(first,{status:'processing-failed',processingStatus:'failed'});
      t.mock.method(f.service.deliveries,'queueUsage',()=>({targets:10000,bytes:512*1024*1024}));
      f.service.deliveries.settleAccepted();
      assert.equal(f.service.store.row('SELECT status FROM batch_deliveries')?.status,'accepted');
      f.service.deliveries.update(first,{status:'processing-failed',processingStatus:'failed'});
      f.service.store.db.exec('UPDATE batch_deliveries SET acceptanceUnknown=1');
      f.service.deliveries.settleAccepted();
      assert.equal(f.service.store.row('SELECT status FROM batch_deliveries')?.status,'processing-failed');
      assert.equal(f.uploads.length,1);assert.deepEqual(f.polls,[]);
  });
}

// delivery-schedule
{
  const week = 7 * 24 * 60 * 60 * 1000;
  function setup(t: TestContext) {
      t.mock.timers.enable({ apis: ['Date'], now: Date.parse('2026-12-01T12:00:00Z') });
      const dir = mkdtempSync(join(tmpdir(), 'pm-delivery-schedule-'));
      const config = new Configuration(dir);
      config.update({ baseUrl: 'https://fixture.invalid/api/openmem/v1', apiKey: 'fixture-key' });
      let store = new Store(join(dir, 'memory.sqlite'), config);
      let deliveries = new Deliveries(store);
      t.after(() => { store.close(); rmSync(dir, { recursive: true, force: true }); });
      store.setSpaceDomains(config.value.baseUrl, 'A', ['编程']);
      store.setSpaceDomains(config.value.baseUrl, 'B', ['编程']);
      const project = store.bindProject('Project', '/project', 'A', config.value.baseUrl, 'claude-code');
      store.db.prepare('UPDATE agent_capture_periods SET startedAt=?').run('2019-01-01T00:00:00.000Z');
      store.db.prepare('UPDATE capture_windows SET startedAt=? WHERE scopeId=?').run('2019-01-01T00:00:00.000Z', project.scopeId);
      store.db.prepare('UPDATE bindings SET boundAt=? WHERE objectId=?').run('2019-01-01T00:00:00.000Z', project.scopeId);
      const session = store.registerSession({ agentType: 'claude-code', nativeSessionId: 'session', cwd: '/project' });
      const record = (id: string, timestamp = new Date().toISOString()) => {
          store.startTurn(session.id, id);
          store.capture(session.id, [{ sourceId: id, raw: { role: 'user', content: id, timestamp } }]);
          seedLegacyBatch(store, session.id, id);
          return { nativeSessionId: 'session', sourceId: id };
      };
      return { get store() { return store; }, get deliveries() { return deliveries; }, config, project, record,
          reopen() { store.close(); store = new Store(join(dir, 'memory.sqlite'), config); deliveries = new Deliveries(store); } };
  }

  test('a seven-day backlog remains executable without creating a second delivery', t => {
      const f = setup(t);
      f.record('waiting'); f.deliveries.queueLive();
      const task = f.deliveries.pending()[0]!;
      t.mock.timers.tick(week + 1);
      f.deliveries.expire(); f.deliveries.queueLive();
      assert.equal(f.deliveries.ready(task)?.batchId,task.batchId);
      assert.deepEqual(f.deliveries.pending().map(item=>item.batchId),[task.batchId]);
      assert.equal(f.store.rows('SELECT id FROM traces').length,1);
  });

  test('restart holds interrupted sends for review past the ordinary retry deadline', t => {
      const f = setup(t); f.record('interrupted'); f.deliveries.queueLive();
      const task = f.deliveries.pending()[0]!;
      f.deliveries.update(task, { status: 'sending', attempts: 1 });
      assert.equal(f.deliveries.isPending(task), true);
      t.mock.timers.tick(5000); f.reopen();
      const recovered = f.store.row('SELECT * FROM batch_deliveries')!;
      assert.equal(recovered.status, 'blocked');
      assert.match(String(recovered.error), /上传结果待核对/);
      assert.equal(recovered.attempts, 1);
      assert.equal(recovered.enqueuedAt, task.enqueuedAt);
      assert.equal(f.store.row('SELECT status FROM batches')!.status, 'blocked');
      assert.equal(f.deliveries.isPending(task), false);
      f.deliveries.queueLive();
      assert.equal(f.deliveries.pending().length, 0);
      assert.equal(f.store.rows('SELECT * FROM batch_deliveries').length, 1);
      t.mock.timers.tick(week - 5000); f.deliveries.expire();
      assert.equal(f.store.row('SELECT status FROM batch_deliveries')!.status, 'blocked');
      assert.equal(f.deliveries.nextRun(), undefined);
  });
}

// upload-scheduler
{
  async function setup(t: TestContext) {
      const dir = mkdtempSync(join(tmpdir(), 'pm-scheduler-'));
      const service = new PluginService(dir, { home: dir, codexRoots: [] });
      t.after(async () => { await service.stop(); rmSync(dir, { recursive: true, force: true }); });
      service.configure({ apiKey: 'fixture-key' });
      service.store.setSpaceDomains(service.config.value.baseUrl, 'A', ['编程']);
      service.store.bindProject('Project', '/project', 'A', service.config.value.baseUrl, 'qwen-code');
      service.cloud.call = async () => ({ success: true, task_id: 'task', status: 'completed', memory_views: { project: { } } }) as any;
      const record = async (id: string, nativeSessionId = id, content = id) => {
          const event = { agentType: 'qwen-code', nativeSessionId, cwd: '/project', turnKey: id };
          await service.event({ ...event, event: 'turn-start', records: [{ sourceId: id, raw: { role: 'user', content, timestamp: new Date().toISOString() } }] });
          await service.event({ ...event, event: 'turn-end', records: reply(id) });
      };
      return { service, record, dir };
  }

  test('a single uploader serves five sessions while each session sends its fragments in order', async t => {
      const {service, record} = await setup(t);
      const text = '正文'.repeat(260);
      for (let i = 0; i < 5; i++) await record('same-source', 'session-' + i, text);
      service.deliveries.queueLive();
      // Lowering the limit forces ready() to pick a replacement before sending.
      service.configure({uploadMaxTokens: 220});
      const calls = new Map<string, string[]>();
      const active = new Set<string>();
      const overlaps: string[] = [];
      let release!: () => void;
      const gate = new Promise<void>(resolve => { release = resolve; });
      let index = 0;
      service.cloud.call = async (_endpoint, body: any) => {
          const session = body.conversation_id;
          if (active.has(session)) overlaps.push(session);
          active.add(session);
          if (!calls.has(session)) calls.set(session, []);
          calls.get(session)!.push(body.messages.map((m: any) => m.content).join(''));
          await gate;
          active.delete(session);
          return {success: true, task_id: 'receipt-' + ++index} as any;
      };
      const flushing = service.sync();
      try {
          await t.waitFor(() => assert.equal(active.size, 1), {timeout: 3000});
          await settle();
          assert.equal(active.size, 1);
          assert.equal(service.store.row("SELECT count(*) n FROM batch_deliveries WHERE status='sending'")!.n, 1);
      } finally {
          release();
          await flushing;
      }
      await service.sync();
      assert.deepEqual(overlaps, []);
      assert.equal(calls.size, 5);
      for (const pieces of calls.values()) {
          assert.ok(pieces.length > 1);
          assert.equal(pieces.join(''), text + 'answer');
      }
      assert.equal(service.store.row("SELECT count(DISTINCT taskId) n FROM batch_deliveries WHERE status='accepted' AND attempts=1")!.n, index);
  });

  test('a new live turn is selected before unsent history', async t => {
      const {service, record} = await setup(t);
      const scope = service.store.memory.resolve('qwen-code', '/project')!;
      t.mock.timers.enable({apis: ['Date'], now: Date.now() + 100});
      service.unbind(scope.id, 'A');
      await record('old');
      t.mock.timers.tick(10);
      service.store.bind(scope.id, 'A', service.config.value.baseUrl);
      const history = () => [...service.deliveries.sessionHistoryBatches(scope.id, 'A', 'old', [{nativeSessionId: 'old', sourceId: 'old'}])];
      assert.equal(history().length, 1);
      assert.equal(service.deliveries.nextPending()?.kind, 'history');
      t.mock.timers.tick(10);
      await record('new');
      const sent: string[] = [];
      service.cloud.call = async (_endpoint, body: any) => {
          sent.push(body.messages[0].content);
          return {success: true, task_id: 'task-' + sent.length} as any;
      };
      await service.sync();
      assert.deepEqual(sent, ['new', 'old']);
      assert.deepEqual(history(), []);
  });

  for (const accepted of [true,false]) test('a rebind waits for the old ' + (accepted ? 'receipt' : 'rejection'), async t => {
      const {service, record} = await setup(t);
      const scope = service.store.memory.resolve('qwen-code', '/project')!;
      t.mock.timers.enable({apis: ['Date'], now: Date.now() + 100});
      await record('old');
      let release!: () => void;
      const gate = new Promise<void>(resolve => { release = resolve; });
      const sent: string[] = [];
      service.cloud.call = async (_endpoint, body: any) => {
          const id = body.messages[0].content;
          sent.push(id);
          if (id === 'old') {
              await gate;
              if (!accepted) throw Object.assign(new Error('rejected'), {uncertain: false});
          }
          return {success: true, task_id: 'task-' + id} as any;
      };
      const flushing = service.sync();
      try {
          await t.waitFor(() => assert.deepEqual(sent, ['old']));
          service.unbind(scope.id, 'A');
          t.mock.timers.tick(10);
          service.store.bind(scope.id, 'A', service.config.value.baseUrl);
          t.mock.timers.tick(10);
          await record('new');
          service.deliveries.queueLive();
          assert.deepEqual(sent, ['old']);
          assert.equal(service.store.row("SELECT count(*) n FROM batch_deliveries WHERE status='pending' AND attempts=0")!.n, 1);
      } finally {
          release();
          await flushing;
      }
      await service.sync();
      assert.deepEqual(sent, ['old','new']);
      assert.equal(service.store.row("SELECT count(*) n FROM batch_deliveries WHERE status='cancelled' AND acceptanceUnknown=0")!.n, accepted ? 0 : 1);
      assert.equal(service.store.row("SELECT count(*) n FROM batch_deliveries WHERE status='accepted' AND attempts=1")!.n, accepted ? 2 : 1);
  });

  test('token rate limits hold later batches without resending an uncertain write', async t => {
      const {service, record} = await setup(t);
      t.mock.timers.enable({apis: ['Date'], now: Date.now() + 100});
      await record('first');
      await record('second');
      const calls: string[] = [];
      service.cloud.call = async (_endpoint, body: any) => {
          calls.push(body.messages[0].content);
          if (calls.length === 1) throw Object.assign(Error('busy'), {businessCode:40309,retryAfterMs:12000});
          return {success:true,task_id:'receipt'} as any;
      };
      await service.sync();
      t.mock.timers.tick(11999);
      await service.sync();
      assert.deepEqual(calls,['first']);
      assert.equal(service.store.row("SELECT count(*) n FROM batch_deliveries WHERE status='blocked' AND acceptanceUnknown=1")!.n,1);
      t.mock.timers.tick(1);
      await service.sync();
      assert.deepEqual(calls,['first','second']);
  });

  test('one sender drains later destinations across the 20 batch work limit', async t => {
      const {service,record} = await setup(t);
      for (let i=0;i<21;i++) await record('queued-'+i,'one');
      service.deliveries.queueLive();
      const scope = service.store.memory.resolve('qwen-code','/project')!;
      service.store.bind(scope.id,'B',service.config.value.baseUrl);
      t.mock.timers.enable({apis:['Date'],now:Date.now()+100});
      await record('latest','one');
      let calls=0;
      service.cloud.call=async()=>({success:true,task_id:'receipt-'+ ++calls}) as any;
      await service.sync();
      assert.equal(calls,20);
      await service.sync();
      assert.equal(calls,23);
      assert.equal(service.store.row("SELECT count(*) n FROM batch_deliveries WHERE status='accepted' AND spaceId='B'")!.n,1);
  });

  test('shutdown drains the in-flight upload and leaves the other destinations unclaimed', async t => {
      const {service, record} = await setup(t);
      const scope = service.store.memory.resolve('qwen-code', '/project')!;
      for (const id of ['B','C','D','E']) service.store.bind(scope.id, id, service.config.value.baseUrl);
      t.mock.timers.enable({apis: ['Date'], now: Date.now() + 100});
      await record('turn');
      const releases: (() => void)[] = [];
      service.cloud.call = async (_endpoint, body: any) => {
          await new Promise<void>(resolve => releases.push(resolve));
          return {success: true, task_id: 'receipt-' + body.space_ids[0]} as any;
      };
      const flushing = service.sync();
      try {
          await t.waitFor(() => assert.equal(releases.length, 1));
          const stopped = service.stop();
          assert.equal(service.store.row("SELECT count(*) n FROM batch_deliveries WHERE status='pending' AND attempts=0")!.n, 4);
          releases[0]!();
          await stopped;
          assert.equal(releases.length, 1);
      } finally {
          releases.forEach(release => release());
          await flushing;
      }
  });

  test('retries grow beyond two attempts without blocking another task or ignoring Retry-After', async t => {
      const { service, record } = await setup(t);
      t.mock.timers.enable({ apis: ['Date'], now: Date.now() });
      await record('A'); await record('B');
      const calls: string[] = [];
      service.cloud.call = async (endpoint, body: any) => {
          if (endpoint === 'get/status') return { status: 'completed', memory_views: { project: { } } } as any;
          const id = body.messages[0].content; calls.push(id);
          if (id === 'A') throw Object.assign(new Error('busy'), { httpStatus: 429, retryAfterMs: 12000 });
          return { success: true, task_id: 'task-B' } as any;
      };
      await service.sync();
      assert.deepEqual(calls, ['A', 'B']);
      let previous = 0;
      for (let attempt = 1; attempt <= 4; attempt++) {
          const row = service.store.row("SELECT * FROM batch_deliveries WHERE status='pending'")!;
          assert.equal(row.attempts, attempt);
          const delay = Number(row.nextRunAt) - Date.now();
          assert.ok(delay >= 12000); assert.ok(delay >= previous); previous = delay;
          await service.sync(); assert.equal(calls.length, attempt + 1);
          t.mock.timers.tick(delay); await service.sync();
      }
      assert.equal(service.store.row("SELECT attempts FROM batch_deliveries WHERE status='pending'")?.attempts, 5);
  });

  async function settle() {
      for (let i = 0; i < 15; i++) await new Promise<void>(resolve => setImmediate(resolve));
  }

  test('shutdown waits for in-flight work before closing SQLite and does not dispatch another task', async t => {
      const { service, record } = await setup(t);
      await record('A', 'one'); await record('B', 'one');
      let finish: ((value: any) => void) | undefined;
      let calls = 0;
      service.cloud.call = async () => { calls++; return new Promise(resolve => { finish = resolve; }); };
      const work = service.sync(); await settle(); assert.ok(finish);
      const stopped = service.stop();
      assert.ok(service.store.row('SELECT 1 AS alive'));
      finish!({ success: true, task_id: 'task' }); await work; await stopped;
      assert.equal(calls, 1);
      assert.throws(() => service.store.row('SELECT 1'));
  });
}
