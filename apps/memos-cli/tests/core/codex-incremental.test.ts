import test from 'node:test';
import assert from 'node:assert/strict';
import { once } from 'node:events';
import { appendFileSync, writeFileSync } from 'node:fs';
import { performance } from 'node:perf_hooks';
import { mkdtemp, mkdir, writeFile, appendFile, rename, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Worker } from 'node:worker_threads';
import { codexReaderVersion } from '../../src/adapters/codex-cli/types.ts';
import { readCodexRollout } from '../../src/adapters/codex-cli/rollout.ts';
import { codexProject, PluginService } from '../helpers/configured-service.ts';
import { createLocalServer } from '../../src/server/http.ts';

const row = (type: string, payload: object, ordinal: number) => ({ type, payload, ordinal, timestamp: new Date(Date.UTC(2026, 0, 1) + ordinal * 1000).toISOString() });
const meta = (id: string, cwd: string) => row('session_meta', { id, cwd, source: 'cli' }, 0);
const turn = (id: string, ordinal: number, content = id) => [
  row('event_msg', { type: 'task_started', turn_id: id, root_turn_id: id }, ordinal),
  row('response_item', { type: 'message', id: id + '-u', role: 'user', content }, ordinal + 1),
  row('response_item', { type: 'message', id: id + '-a', role: 'assistant', phase: 'final_answer', content: id + ' done' }, ordinal + 2),
  row('event_msg', { type: 'task_complete', turn_id: id }, ordinal + 3),
];
const jsonl = (rows: unknown[]) => rows.map(value => JSON.stringify(value)).join('\n') + '\n';
async function fixture(t: test.TestContext, sessions: string[], configure = false) {
  const directory = await mkdtemp(join(tmpdir(), 'pm-codex-incremental-'));
  const sources = join(directory, 'sources'), project = join(directory, 'project');
  await mkdir(sources); await mkdir(project);
  const service = new PluginService(join(directory, 'data'), { codexRoots: [sources] });
  if (configure) service.configure({apiKey:'fixture'});
  const native = codexProject(service.store, project, sessions);
  const { scopeId } = service.store.bindProject(native.name, project, 'A', service.config.value.baseUrl, 'codex-cli', '', false, native);
  service.store.db.exec("UPDATE agent_capture_periods SET startedAt='2025-01-01T00:00:00.000Z'; UPDATE capture_windows SET startedAt='2025-01-01T00:00:00.000Z'");
  t.after(async () => { await service.stop(); await rm(directory, { recursive: true, force: true }); });
  return { service, sources, project, scopeId };
}

test('a Codex rollout appended after acceptance queues just the late record at its source time', async t => {
  const {service,sources,project}=await fixture(t, ['accepted'], true);
  const path=join(sources,'rollout-accepted.jsonl');
  service.store.db.exec("UPDATE bindings SET boundAt='2025-01-01T00:00:00.000Z',captureStartsAt='2025-01-01T00:00:00.000Z'");
  await writeFile(path,jsonl([meta('accepted',project),...turn('first',1)]));
  await service.codex.flush(true);
  const {deliveries,store}=service;
  deliveries.queueLive();
  const original=deliveries.nextPending()!;
  assert.ok(original);
  deliveries.update(original,{status:'accepted',attempts:1,taskId:'first'});
  const extra=row('response_item',{type:'message',id:'extra',role:'assistant',content:'late',phase:'final_answer'},5);
  await appendFile(path,jsonl([extra]));
  await service.codex.flush(true);
  deliveries.queueLive();
  deliveries.queueLive();
  assert.equal(store.row('SELECT messages FROM batches WHERE id=?',original.batchId)?.messages,original.messages);
  const messages=deliveries.pending().flatMap(batch=>JSON.parse(batch.messages));
  assert.deepEqual(messages.map(m=>[m.content,m.chat_time]),[['late',extra.timestamp]]);
});

test('an appended Codex turn leaves unrelated rounds, trace ownership and batches untouched', async t => {
  const { service, sources, project } = await fixture(t, ['active', 'unrelated']);
  service.store.db.exec("UPDATE bindings SET boundAt='2025-01-01T00:00:00.000Z'");
  const path = join(sources, 'rollout-active.jsonl');
  await writeFile(path, jsonl([meta('active', project), ...turn('first', 1)]));
  await writeFile(join(sources, 'rollout-unrelated.jsonl'), jsonl([meta('unrelated', project), ...turn('untouched', 1)]));
  await service.codex.flush(true);
  const other = service.store.row("SELECT * FROM codex_rounds WHERE rootTurnId='untouched'")!;
  const old = service.store.row("SELECT * FROM codex_rounds WHERE rootTurnId='first'")!;
  const snapshots = service.store.rows('SELECT * FROM batches ORDER BY id');
  assert.equal(snapshots.length, 2);
  service.store.db.exec(`CREATE TEMP TRIGGER unrelated_trace_update BEFORE UPDATE ON traces
    WHEN OLD.conversationId IN ('${other.conversationId}','${old.conversationId}')
    BEGIN SELECT RAISE(ABORT,'unrelated trace was rewritten'); END`);
  service.store.db.exec(`CREATE TEMP TRIGGER unrelated_round_update BEFORE UPDATE ON codex_rounds
    WHEN OLD.rootTurnId IN ('untouched','first')
    BEGIN SELECT RAISE(ABORT,'unrelated round was recomputed'); END`);
  await appendFile(path, jsonl(turn('new', 10)));
  await service.codex.flush(true);
  assert.deepEqual(service.store.row("SELECT * FROM codex_rounds WHERE rootTurnId='untouched'"), other);
  assert.deepEqual(service.store.row("SELECT * FROM codex_rounds WHERE rootTurnId='first'"), old);
  for (const batch of snapshots) assert.deepEqual(service.store.row('SELECT * FROM batches WHERE id=?', String(batch.id)), batch);
  assert.equal(service.store.rows('SELECT * FROM codex_rounds').length, 3);
});

test('Codex polling reads source metadata from a covering index', async t => {
  const { service: { store, codex } } = await fixture(t, ['stable']);
  const calls = t.mock.method(store, 'rows');
  await codex.plan(false, {});
  const query = calls.mock.calls.find(call => /FROM codex_sources\b/i.test(call.arguments[0]));
  assert.ok(query);
  const [sql, ...args] = query.arguments;
  const plan = store.rows('EXPLAIN QUERY PLAN ' + sql, ...args);
  assert.ok(plan.some(row => String(row.detail).includes('COVERING INDEX')));
});

test('unchanged polling never fetches every persisted reader body or prepares every historical upload', async t => {
  const { service, sources, project } = await fixture(t, ['stable']);
  await writeFile(join(sources, 'rollout-stable.jsonl'), jsonl([meta('stable', project), ...turn('stable-turn', 1)]));
  await service.codex.flush(true);
  const read = service.store.rows.bind(service.store);
  t.mock.method(service.store, 'rows', (query: string, ...values: any[]) => {
    assert.doesNotMatch(query, /SELECT path,state,nativeSessionId,error,updatedAt FROM codex_sources/);
    assert.doesNotMatch(query, /SELECT \* FROM codex_rounds ORDER BY/);
    return read(query, ...values);
  });
  await service.codex.flush(true);
});

for (const force of [false, true]) {
  test(`Codex ${force ? 'forced' : 'periodic'} discovery reuses unchanged rollout headers`, async t => {
    const { service: { codex }, sources, project } = await fixture(t, ['stable', 'active', 'new']);
    t.mock.timers.enable({ apis: ['Date'], now: Date.now() });
    const stable = join(sources, 'rollout-stable.jsonl'), active = join(sources, 'rollout-active.jsonl');
    const header = (path: string) => codex.sourceHeaders.find(item => item.path === path);
    await writeFile(stable, jsonl([meta('stable', project), ...turn('first', 1)]));
    await writeFile(active, jsonl([meta('active', project), ...turn('second', 1)]));
    await codex.plan(false);
    const original = header(stable), previous = header(active);
    assert.ok(original && previous);

    await appendFile(active, jsonl(turn('third', 5)));
    const added = join(sources, 'rollout-new.jsonl');
    await writeFile(added, jsonl([meta('new', project)]));
    if (!force) t.mock.timers.tick(10_000);
    await codex.plan(force);
    assert.equal(header(stable), original);
    assert.equal(header(added)?.id, 'new');
    assert.equal(header(active)?.id, 'active');
    assert.notEqual(header(active), previous);

    const replacement = join(sources, 'replacement.tmp');
    await writeFile(replacement, jsonl([meta('replacement', project)]));
    await rename(replacement, active);
    if (!force) t.mock.timers.tick(10_000);
    await codex.plan(force);
    assert.equal(header(active)?.id, 'replacement');
    assert.equal(header(stable), original);
  });

  test(`Codex ${force ? 'forced' : 'periodic'} discovery forgets deleted child rollouts with no saved source`, async t => {
    const { service: { codex }, sources, project } = await fixture(t, ['parent']);
    t.mock.timers.enable({ apis: ['Date'], now: Date.now() });
    const path = join(sources, 'rollout-child.jsonl');
    const source = { subagent: { thread_spawn: { parent_thread_id: 'parent' } } };
    await writeFile(path, jsonl([row('session_meta', { id: 'child', cwd: project, source }, 0)]));
    const plan = await codex.plan(false);
    assert.equal(plan?.headers[0]?.path, path);
    assert.deepEqual(plan?.updates, []);
    assert.deepEqual(plan?.pending, []);
    assert.ok(codex['headerStats'].has(path));

    await rm(path);
    if (!force) t.mock.timers.tick(10_000);
    await codex.plan(force);
    assert.deepEqual(codex.sourceHeaders, []);
    assert.equal(codex['headerStats'].has(path), false);
  });
}

test('Codex checkpoints reference only identical committed messages and preserve raw and pending evidence', async t => {
  const {service,sources,project} = await fixture(t,['references']);
  const path = join(sources,'rollout-references.jsonl');
  await writeFile(path,jsonl([meta('references',project),...turn('done',1),...turn('active',10).slice(0,2)]));
  await service.codex.flush(true);
  const {store} = service;
  const encoded = String(store.row('SELECT state FROM codex_sources WHERE path=?',path)!.state);
  const [done,active] = JSON.parse(encoded).parser.snapshot.turns;
  assert.ok(done.records.every((r:any) => !('message' in r) && r.messageHash));
  assert.equal(active.records[0].message.role,'user');
  const state = store.codex.restoreCheckpoint(path,encoded)!;
  const original = (await readCodexRollout(path)).state.parser.snapshot.turns;
  assert.deepEqual(state.parser.snapshot.turns.map(turn => turn.records),JSON.parse(JSON.stringify(original.map(turn => turn.records))));
  assert.deepEqual(done.records.map((r:any) => r.raw),JSON.parse(JSON.stringify(original[0]!.records.map(r=>r.raw))));
  const before = store.rows('SELECT id,message FROM traces ORDER BY id');
  store.db.prepare("UPDATE traces SET message='{}' WHERE id=?").run(Number(before[0]!.id));
  assert.equal(store.codex.restoreCheckpoint(path,encoded),undefined);
  const fallback = JSON.parse(store.codex.checkpoint(state)!);
  assert.deepEqual(fallback.parser.snapshot.turns[0].records[0].message,JSON.parse(String(before[0]!.message)));
  store.db.prepare('UPDATE traces SET message=? WHERE id=?').run(String(before[0]!.message),Number(before[0]!.id));
  assert.equal(store.codex.restoreCheckpoint(path+'-other',encoded),undefined);
  await service.stop();
  const next = new PluginService(join(sources,'..','data'),{codexRoots:[sources]});
  t.after(()=>next.stop());
  await appendFile(path,jsonl(turn('active',10).slice(2)));
  await next.codex.flush(true);
  assert.deepEqual(next.store.rows('SELECT id,message FROM traces ORDER BY id LIMIT 3'),before);
  assert.equal(next.store.row('SELECT count(*) n FROM traces')!.n,4);
});

test('checkpoint raw references round-trip exact content without changing the live parser', async t => {
  const {service,sources,project} = await fixture(t,['raw']);
  const path = join(sources,'rollout-raw.jsonl');
  const content = 'original tool and message content';
  await writeFile(path,jsonl([meta('raw',project),...turn('done',1,content),...turn('active',10,content).slice(0,2)]));
  await service.codex.flush(true);
  const {store} = service;
  const saved = () => String(store.row('SELECT state FROM codex_sources WHERE path=?',path)!.state);
  const state = store.codex.restoreCheckpoint(path,saved())!;
  const record = state.parser.snapshot.turns[0]!.records[0]!;
  for (const raw of [
    {message:{content}}, {payload:{item:{message:{content}}}},
    {payload:{output:content,call_id:'call'}}, {payload:{content}},
  ]) {
    record.raw = raw;
    const original = JSON.stringify(state);
    const body = store.codex.checkpoint(state)!;
    const encoded = JSON.parse(body);
    const stored = encoded.parser.snapshot.turns;
    assert.equal(JSON.stringify(stored[0].records[0].raw),JSON.stringify(raw).replace(JSON.stringify(content),'null'));
    assert.deepEqual(stored[1],JSON.parse(original).parser.snapshot.turns[1]);
    assert.equal(JSON.stringify(state),original);
    assert.deepEqual(store.codex.restoreCheckpoint(path,body),JSON.parse(original));
    stored[0].records[0].rawRef = 100;
    assert.equal(store.codex.restoreCheckpoint(path,JSON.stringify(encoded)),undefined);
  }
  record.raw = {payload:{output:null,content:content+' ',arguments:content}};
  const untouched = JSON.parse(store.codex.checkpoint(state)!).parser.snapshot.turns[0].records[0];
  assert.deepEqual(untouched.raw,record.raw);
  assert.equal(untouched.rawRef,undefined);
});

test('v15 upgrade and broken references recover without replacing an accepted batch or losing tool pairs', async t => {
  const {service,sources,project} = await fixture(t,['upgrade'],true);
  const path = join(sources,'rollout-upgrade.jsonl');
  const [start,user,answer,end] = turn('first',1);
  await writeFile(path,jsonl([meta('upgrade',project),start,user,
    row('response_item',{type:'function_call',name:'shell',call_id:'c',arguments:'{}'},3),
    row('response_item',{type:'function_call_output',call_id:'c',output:'long tool output for checkpoint recovery'},4),answer,end]));
  const {store,deliveries,codex} = service;
  store.db.exec("UPDATE bindings SET boundAt='2025-01-01T00:00:00.000Z',captureStartsAt='2025-01-01T00:00:00.000Z'");
  await codex.flush(true);
  deliveries.queueLive();
  const batch = deliveries.nextPending()!;
  deliveries.update(batch,{status:'accepted',attempts:1,taskId:'first'});
  const saved = () => String(store.row('SELECT state FROM codex_sources WHERE path=?',path)!.state);
  const prior = store.codex.restoreCheckpoint(path,saved())!;
  const original = store.rows('SELECT * FROM traces ORDER BY id');
  const frozen = store.rows('SELECT * FROM batches');
  store.db.prepare("UPDATE codex_sources SET state=?,updatedAt='2026-01-02'").run(JSON.stringify({...prior,version:15}));
  const apply = t.mock.method(store.codex,'apply');
  await codex.flush(true);
  assert.equal(apply.mock.callCount(),0);
  assert.deepEqual(store.codex.restoreCheckpoint(path,saved()),prior);
  const v16 = JSON.parse(saved());
  const tool = v16.parser.snapshot.turns[0].records[2];
  assert.equal(tool.raw.payload.output,null);
  tool.raw = prior.parser.snapshot.turns[0]!.records[2]!.raw;
  delete tool.rawRef;
  v16.version = 16;
  store.db.prepare("UPDATE codex_sources SET state=?,updatedAt='2026-01-02T01:00:00Z'").run(JSON.stringify(v16));
  await codex.flush(true);
  assert.equal(apply.mock.callCount(),0);
  assert.deepEqual(store.codex.restoreCheckpoint(path,saved()),prior);
  const invalid = JSON.parse(saved());
  assert.equal(invalid.parser.snapshot.turns[0].records[2].raw.payload.output,null);
  assert.ok(invalid.parser.snapshot.turns[0].records.every((r:any) => r.messageHash));
  invalid.parser.snapshot.turns[0].records[1].traceId = -1;
  store.db.prepare("UPDATE codex_sources SET state=?,updatedAt='2026-01-03'").run(JSON.stringify(invalid));
  await codex.flush(true);
  deliveries.queueLive();
  assert.deepEqual(store.codex.restoreCheckpoint(path,saved()),prior);
  assert.deepEqual(store.rows('SELECT * FROM traces ORDER BY id'),original);
  assert.deepEqual(store.rows('SELECT * FROM batches'),frozen);
  assert.equal(store.row('SELECT captureStatus FROM codex_rounds')!.captureStatus,'complete');
  assert.equal(deliveries.pending().length,0);
});

test('upgrading reuses a stable checkpoint without reading rollout bytes and captures the next append once', async t => {
  const { service, sources, project } = await fixture(t, ['stable']);
  const path = join(sources, 'rollout-stable.jsonl');
  await writeFile(path, jsonl([meta('stable', project), ...turn('first', 1)]));
  await service.codex.flush(true);
  const saved = service.store.row('SELECT state,updatedAt FROM codex_sources WHERE path=?', path)!;
  const state = service.store.codex.restoreCheckpoint(path,String(saved.state))!;
  const reopened = await readCodexRollout(path, state, undefined, () => assert.fail('read unchanged rollout bytes'));
  assert.equal(reopened.changed, false);
  await service.stop();
  const next = new PluginService(join(sources, '..', 'data'), {codexRoots:[sources]});
  t.after(() => next.stop());
  await next.codex.flush(true);
  assert.deepEqual(next.store.row('SELECT state,updatedAt FROM codex_sources WHERE path=?', path), saved);
  await appendFile(path, jsonl(turn('second', 10)));
  await next.codex.flush(true);
  await next.codex.flush(true);
  assert.equal(next.store.row('SELECT count(*) n FROM traces')!.n, 4);
});

test('a v14 checkpoint without collaboration survives migration without replaying its turns', async t => {
  const {service, sources, project} = await fixture(t, ['legacy']);
  const path = join(sources, 'rollout-legacy.jsonl');
  await writeFile(path, jsonl([meta('legacy', project), ...turn('first', 1), turn('empty', 5)[0]]));
  await service.codex.flush(true);
  const legacy = service.store.codex.restoreCheckpoint(path,String(service.store.row('SELECT state FROM codex_sources')!.state))!;
  service.store.db.prepare("UPDATE codex_sources SET state=json_remove(json_set(?,'$.version',14),'$.changedAt')").run(JSON.stringify(legacy));
  service.store.db.exec('PRAGMA user_version=5');
  await service.stop();
  const next = new PluginService(join(sources, '..', 'data'), {codexRoots:[sources]});
  t.after(() => next.stop());
  assert.equal(next.store.row("SELECT json_extract(state,'$.version') v FROM codex_sources")!.v, 14);
  const apply = t.mock.method(next.store.codex, 'apply');
  await next.codex.flush(true);
  assert.equal(apply.mock.callCount(), 0);
  const state = next.store.codex.restoreCheckpoint(path,String(next.store.row('SELECT state FROM codex_sources')!.state))!;
  assert.equal(state.version, codexReaderVersion);
  await readCodexRollout(path, state, undefined, () => assert.fail('legacy fingerprint was not refreshed'));
});

test('Codex ignores archived sessions in discovery, saved paths and explicit Hooks', async t => {
  const { service, sources, project } = await fixture(t, ['archived']);
  const archive = join(sources, 'archived_sessions');
  await mkdir(archive);
  const path = join(archive, 'rollout-archived.jsonl');
  await writeFile(path, jsonl([meta('archived', project), ...turn('old', 1)]));
  service.store.db.prepare("INSERT INTO codex_sources(path,nativeSessionId,updatedAt) VALUES(?,'archived','2026-01-01')").run(path);
  await service.codex.flush(true);
  assert.equal(await service.codex.activation({agentType:'codex-cli',nativeSessionId:'archived',cwd:project,raw:{transcript_path:path}}), false);
  assert.equal(service.store.row('SELECT count(*) n FROM traces')!.n, 0);
  assert.equal(service.store.row('SELECT state FROM codex_sources WHERE path=?', path)!.state, null);
});

test('cold Codex recovery keeps real HTTP health probes responsive during parsing and commits', { timeout: 60000 }, async t => {
  const { service, sources, project } = await fixture(t, ['large', 'live']);
  await writeFile(join(sources, 'rollout-large.jsonl'), jsonl([meta('large', project),
    ...Array.from({ length: 300 }, (_, index) => turn('large-' + index, index * 4 + 1, 'x'.repeat(24000))).flat()]));
  const server = createLocalServer(service);
  server.listen(0, '127.0.0.1'); await once(server, 'listening');
  t.after(() => new Promise<void>(resolve => { server.closeAllConnections(); server.close(() => resolve()); }));
  const address = server.address(); assert.ok(address && typeof address !== 'string');
  const probe = new Worker(`const {parentPort,workerData}=require('node:worker_threads');let stopped=false;
    parentPort.on('message',()=>{stopped=true});(async()=>{const samples=[];parentPort.postMessage('ready');
    while(!stopped){const start=performance.now();try{const r=await fetch(workerData,{signal:AbortSignal.timeout(1500)});await r.text();samples.push({ms:performance.now()-start,ok:r.ok})}catch(e){samples.push({ms:performance.now()-start,error:e.message})}await new Promise(r=>setTimeout(r,10))}
    parentPort.postMessage(samples);parentPort.close()})();`, { eval: true, workerData: `http://127.0.0.1:${address.port}/api/health` });
  t.after(() => probe.terminate());
  await once(probe, 'message');
  // Discovery can see a session just before its Hook arrives.
  const live = join(sources, 'rollout-live.jsonl');
  await writeFile(live, jsonl([meta('live', project), ...turn('live-turn', 1500).slice(0, 2)]));
  const apply = t.mock.method(service.store.codex, 'apply');
  const polling = service.codex.flush(true);
  await t.waitFor(() => assert.ok(service.store.row('SELECT 1 FROM codex_rounds')), {timeout: 30000});
  const baseline = performance.eventLoopUtilization();
  await appendFile(live, jsonl(turn('live-turn', 1500).slice(2)));
  const context = await service.codex.context({agentType:'codex-cli', nativeSessionId:'live', nativeTurnId:'live-turn',
    cwd:project, event:'trace-available', records:[], raw:{transcript_path:live}});
  assert.ok(context);
  assert.ok(Number(service.store.row('SELECT count(*) n FROM codex_rounds')!.n) < 301, 'Hook waited for all history');
  await polling;
  const idle = 1 - performance.eventLoopUtilization(baseline).utilization;
  t.diagnostic('main thread idle during commits ' + (idle * 100).toFixed(1) + '%');
  assert.ok(idle > 0.5);
  const done = once(probe, 'message'); probe.postMessage('stop');
  const [samples] = await done as [Array<{ ms: number; ok?: boolean; error?: string }>];
  t.diagnostic(`health probes=${samples.length}, max latency=${Math.round(Math.max(...samples.map(sample => sample.ms)))}ms`);
  assert.ok(samples.length > 1);
  assert.ok(samples.every(sample => sample.ok && sample.ms < 1000), JSON.stringify(samples.filter(sample => !sample.ok || sample.ms >= 1000)));
  assert.equal(service.store.rows('SELECT * FROM codex_rounds').length, 301);
  assert.equal(apply.mock.callCount(), 301, 'resuming the background plan should not replay committed rounds');
  assert.equal(service.store.row("SELECT count(*) n FROM traces WHERE conversationId=?", context.conversationId)!.n, 2);
  await service.codex.flush(true);
  assert.equal(apply.mock.callCount(), 301, 'the paused plan must not replace a newer checkpoint');
});

test('a binding change during background parsing preserves the local checkpoint without authorizing a new destination', async t => {
  const { service, sources, project } = await fixture(t, ['rebound']);
  const path = join(sources, 'rollout-rebind.jsonl');
  await writeFile(path, jsonl([meta('rebound', project), ...turn('before-rebind', 1)]));
  const work = service.codex.flush(true);
  const scope = service.store.memory.resolve('codex-cli', project, true, 'rebound')!;
  service.store.unbind(scope.id, 'A');
  await work;
  assert.equal(service.store.rows('SELECT * FROM traces').length, 2);
  assert.equal(service.store.rows('SELECT * FROM codex_sources').length, 1);
  assert.equal(service.store.rows('SELECT * FROM batch_deliveries').length, 0);
  service.store.bind(scope.id, 'A', service.config.value.baseUrl);
  service.store.db.exec("UPDATE agent_capture_periods SET startedAt='2025-01-01T00:00:00.000Z'; UPDATE capture_windows SET startedAt='2025-01-01T00:00:00.000Z' WHERE endedAt IS NULL");
  await service.codex.flush(true);
  assert.equal(service.store.rows('SELECT * FROM traces').length, 2);
});

test('a partially committed recovery replays canonical messages once after restarting', async t => {
  const { service, sources, project } = await fixture(t, ['restart']);
  const path = join(sources, 'rollout-restart.jsonl');
  await writeFile(path, jsonl([meta('restart', project), ...turn('one', 1), ...turn('two', 10)]));
  const apply = service.store.codex.apply.bind(service.store.codex);
  t.mock.method(service.store.codex, 'apply', (...args: Parameters<typeof apply>) => {
    const result = apply(...args);
    queueMicrotask(() => service.codex.close());
    return result;
  });
  await service.codex.flush(true);
  const initial = service.store.rows('SELECT id,sourceId,message FROM traces ORDER BY id');
  assert.equal(initial.length, 2);
  assert.equal(service.store.rows('SELECT * FROM codex_sources').length, 0);
  const location = service.store.db.location()!;
  await service.stop();
  const reopened = new PluginService(join(location, '..'), { codexRoots: [sources] });
  t.after(() => reopened.stop());
  await reopened.codex.flush(true);
  assert.equal(reopened.store.rows('SELECT * FROM traces').length, 4);
  assert.deepEqual(reopened.store.rows('SELECT id,sourceId,message FROM traces ORDER BY id LIMIT 2'), initial);
  await reopened.codex.flush(true);
  assert.equal(reopened.store.rows('SELECT * FROM traces').length, 4);
});

test('an offline source move and a recovered read error keep canonical rounds complete', async t => {
  const { service, sources, project } = await fixture(t, ['offline']);
  const path = join(sources, 'rollout-offline.jsonl'), archived = join(sources, 'rollout-archive.jsonl');
  const content = jsonl([meta('offline', project), ...turn('offline-turn', 1)]);
  await writeFile(path, content);
  await service.codex.flush(true);
  const ids = service.store.rows('SELECT id,sourceId,message FROM traces ORDER BY id');
  await rm(path);
  await service.codex.flush(true);
  assert.equal(service.store.row('SELECT captureStatus FROM codex_rounds')!.captureStatus, 'incomplete');
  await writeFile(path, content);
  await service.codex.flush(true);
  assert.equal(service.store.row('SELECT captureStatus FROM codex_rounds')!.captureStatus, 'complete');
  const directory = join(service.store.db.location()!, '..');
  await service.stop();
  await rm(path); await writeFile(archived, content);
  const reopened = new PluginService(directory, {codexRoots:[sources]});
  try {
    await reopened.codex.flush(true);
    assert.equal(reopened.store.row('SELECT captureStatus FROM codex_rounds')!.captureStatus, 'complete');
    assert.equal(reopened.store.row('SELECT 1 FROM codex_sources WHERE path=?', path), undefined);
    assert.deepEqual(reopened.store.rows('SELECT id,sourceId,message FROM traces ORDER BY id'), ids);
  } finally { await reopened.stop(); }
});

test('retention invalidates the Worker checkpoint cache and an append cannot restore expired message bodies', async t => {
  const { service, sources, project } = await fixture(t, ['expiry']);
  const path = join(sources, 'rollout-expiry.jsonl');
  await writeFile(path, jsonl([meta('expiry', project), ...turn('expired-turn', 1, 'EXPIRED_BODY_MARKER')]));
  await service.codex.flush(true);
  const listing = async () => (await service.sessionIndex()).sessions.find(s => s.nativeSessionId === 'expiry');
  assert.equal((await listing())?.turnCount, 1);
  const before = String(service.store.row('SELECT updatedAt FROM codex_sources WHERE path=?', path)!.updatedAt);
  service.store.db.exec("UPDATE traces SET createdAt='2000-01-01T00:00:00.000Z'");
  assert.equal(service.store.expireLiveTraces(service.deliveries), 2);
  assert.equal(await listing(), undefined);
  assert.ok(String(service.store.row('SELECT updatedAt FROM codex_sources WHERE path=?', path)!.updatedAt) > before);
  await service.codex.flush(true);
  await appendFile(path, jsonl(turn('surviving-turn', 10)));
  await service.codex.flush(true);
  assert.equal(service.store.rows('SELECT * FROM traces').length, 2);
  assert.equal((await listing())?.turnCount, 1);
  assert.doesNotMatch(String(service.store.row('SELECT state FROM codex_sources WHERE path=?', path)!.state), /EXPIRED_BODY_MARKER/);
});

test('completing a partial JSON line restores existing rounds and their upload batches, including after restart', async t => {
  const { service, sources, project } = await fixture(t, ['partial']);
  service.store.db.exec("UPDATE bindings SET boundAt='2025-01-01T00:00:00.000Z'");
  const path = join(sources, 'rollout-partial-recovery.jsonl');
  await writeFile(path, jsonl([meta('partial', project), ...turn('one', 1), ...turn('two', 10)]));
  await service.codex.flush(true);
  const ids = service.store.rows('SELECT id,sourceId FROM traces ORDER BY id');
  const line = JSON.stringify(row('event_msg', {type:'token_count'}, 20));
  await appendFile(path, line.slice(0, 35));
  await service.codex.flush(true);
  assert.ok(service.store.rows('SELECT captureStatus FROM codex_rounds').every(r => r.captureStatus === 'incomplete'));
  const directory = join(service.store.db.location()!, '..');
  await service.stop();
  await appendFile(path, line.slice(35) + '\n');
  const reopened = new PluginService(directory, {codexRoots:[sources]});
  try {
    await reopened.codex.flush(true);
    assert.ok(reopened.store.rows('SELECT captureStatus FROM codex_rounds').every(r => r.captureStatus === 'complete'));
    assert.equal(reopened.store.batches().length, 2);
    assert.ok(reopened.store.batches().every(batch => batch.status === 'pending'));
    assert.deepEqual(reopened.store.rows('SELECT id,sourceId FROM traces ORDER BY id'), ids);
    await reopened.codex.flush(true);
    assert.ok(reopened.store.batches().every(batch => batch.status === 'pending'));
  } finally { await reopened.stop(); }
});

test('late root attribution moves an execution atomically and preserves canonical message identities', async t => {
  const { service, sources, project } = await fixture(t, ['root-correction']);
  const path = join(sources, 'rollout-root-correction.jsonl');
  await writeFile(path, jsonl([meta('root-correction', project), ...turn('execution', 1)]));
  await service.codex.flush(true);
  const ids = service.store.rows('SELECT id,sourceId,message FROM traces ORDER BY id');
  await appendFile(path, jsonl([
    row('event_msg', {type:'task_started', turn_id:'execution', root_turn_id:'actual-root'}, 10),
    row('event_msg', {type:'task_complete', turn_id:'execution'}, 11),
  ]));
  await service.codex.flush(true);
  assert.equal(service.store.row("SELECT captureStatus FROM codex_rounds WHERE rootTurnId='actual-root'")!.captureStatus, 'complete');
  assert.equal(service.store.rows("SELECT * FROM codex_execution_sources WHERE rootTurnId='execution'").length, 0);
  assert.deepEqual(service.store.rows('SELECT id,sourceId,message FROM traces ORDER BY id'), ids);
  await service.codex.flush(true);
  assert.equal(service.store.rows('SELECT * FROM traces').length, 2);
});

test('a new-session Hook arriving during capture is processed before its context returns', async t => {
  const { service, sources, project } = await fixture(t, ['before-hook', 'concurrent-hook']);
  await writeFile(join(sources, 'rollout-before-hook.jsonl'), jsonl([meta('before-hook', project), ...turn('before', 1)]));
  await service.codex.flush(true);
  const capture = service.codex as unknown as {read(force: boolean): Promise<unknown>};
  const read = capture.read.bind(capture);
  let release!: () => void, ready!: () => void, paused = false;
  const gate = new Promise<void>(resolve => { release = resolve; });
  const planned = new Promise<void>(resolve => { ready = resolve; });
  t.mock.method(capture, 'read', async (force: boolean) => {
    const plan = await read(force);
    if (!paused) { paused = true; ready(); await gate; }
    return plan;
  });
  t.after(() => release());
  const polling = service.codex.flush(true);
  await planned;
  const path = join(sources, 'rollout-concurrent-hook.jsonl');
  await writeFile(path, jsonl([meta('concurrent-hook', project), ...turn('new-hook', 10).slice(0, 2)]));
  const hook = service.codex.context({agentType:'codex-cli', nativeSessionId:'concurrent-hook', nativeTurnId:'new-hook', cwd:project,
    event:'turn-start', records:[], raw:{transcript_path:path}});
  for (let i = 0; i < 1000 && !service.store.row("SELECT 1 FROM codex_receipts WHERE json_extract(event,'$.nativeSessionId')='concurrent-hook'"); i++)
    await new Promise<void>(resolve => setImmediate(resolve));
  release(); await polling;
  const context = await hook;
  assert.ok(context, 'the originating Hook must receive this new session context');
  assert.equal(service.store.session(context.sessionId)!.nativeSessionId, 'concurrent-hook');
  assert.equal(service.store.row("SELECT status FROM codex_receipts WHERE json_extract(event,'$.nativeSessionId')='concurrent-hook'")!.status, 'processed');
});

test('a warmed Hook validates only relevant sources when an unrelated directory is unreadable', async t => {
  const { service, sources, project } = await fixture(t, ['hook-local']);
  const unrelated = join(sources, 'unrelated');
  await mkdir(unrelated);
  await writeFile(join(sources, 'rollout-hook-local.jsonl'), jsonl([meta('hook-local', project), ...turn('local', 1).slice(0, 2)]));
  await service.codex.flush(true);
  const {chmod} = await import('node:fs/promises');
  await chmod(unrelated, 0);
  try {
    assert.equal(await service.codex.activation({agentType:'codex-cli', nativeSessionId:'hook-local', cwd:project}), true);
  } finally { await chmod(unrelated, 0o700); }
});

test('native tool identity and initialization parse task bodies outside the HTTP event loop', async t => {
  const { service, sources, project } = await fixture(t, ['tool-off-thread']);
  const path = join(sources, 'rollout-tool-off-thread.jsonl');
  const marker = 'TASK_BODY_WORKER_REGRESSION';
  await writeFile(path, jsonl([meta('tool-off-thread', project), ...turn('live-tool', 1, marker.repeat(3000)).slice(0, 2)]));
  await service.codex.flush(true);
  const parse = JSON.parse;
  let nativeParses = 0;
  t.mock.method(JSON, 'parse', (...args: Parameters<typeof JSON.parse>) => {
    if (args[0].includes(marker)) nativeParses++;
    return parse(...args);
  });
  assert.equal((await service.codex.toolTurn('tool-off-thread', 'live-tool'))?.cwd, project);
  assert.equal(await service.codex.initializationStart('tool-off-thread', 'live-tool'), row('', {}, 1).timestamp);
  assert.equal(nativeParses, 0, 'native task bodies must not be reparsed on the main thread');
});

test('host title metadata refreshes during idle capture without new Codex messages', async t => {
  const { service, sources, project } = await fixture(t, ['title-only']);
  const index = join(sources, '..', 'session_index.jsonl');
  await writeFile(join(sources, 'rollout-title-only.jsonl'), jsonl([meta('title-only', project), ...turn('title-turn', 1)]));
  const title = (name: string, time: string) => JSON.stringify({id:'title-only', thread_name:name, updated_at:time}) + '\n';
  await writeFile(index, title('Before rename', '2026-12-13T00:00:00Z'));
  await service.codex.flush(true);
  await service.refreshSessionTitles();
  assert.equal(service.store.row("SELECT title FROM sessions WHERE nativeSessionId='title-only'")!.title, 'Before rename');
  await writeFile(index, title('After rename', '2026-12-14T00:00:00Z'));
  await service.refreshSessionTitles();
  assert.equal(service.store.row("SELECT title FROM sessions WHERE nativeSessionId='title-only'")!.title, 'After rename');
});

test('concurrent identity requests share the Worker without mixing their replies', async t => {
  const { service, sources, project } = await fixture(t, ['alpha', 'beta']);
  for (const id of ['alpha', 'beta']) await writeFile(join(sources, 'rollout-' + id + '.jsonl'),
    jsonl([meta(id, project), ...turn('live-' + id, id === 'alpha' ? 1 : 10).slice(0, 2)]));
  const [first, second, directory, started] = await Promise.all([
    service.codex.toolTurn('alpha', 'live-alpha'), service.codex.toolTurn('beta', 'live-beta'),
    service.codex.sessionDirectory('beta'), service.codex.initializationStart('alpha', 'live-alpha'),
    service.codex.flush(true),
  ]);
  assert.equal(first?.startedAt, row('', {}, 1).timestamp);
  assert.equal(second?.startedAt, row('', {}, 10).timestamp);
  assert.equal(directory, project);
  assert.equal(started, row('', {}, 1).timestamp);
});

test('DSH title metadata refreshes when there is no active Codex binding', async t => {
  const { service, sources, project, scopeId } = await fixture(t, []);
  service.store.unbind(scopeId, 'A');
  service.store.bindProject('DSH project', project, 'A', service.config.value.baseUrl, 'deepseek-harness');
  const session = service.store.registerSession({agentType:'deepseek-harness', nativeSessionId:'dsh-title', cwd:project});
  const home = join(sources, '..', 'dsh-home'), directory = join(home, 'storages/session_projcache/sessions');
  await mkdir(directory, {recursive:true});
  const previous = process.env.DSH_HOME;
  process.env.DSH_HOME = home;
  t.after(() => { if (previous === undefined) delete process.env.DSH_HOME; else process.env.DSH_HOME = previous; });
  const title = async (name: string, seq: number) => writeFile(join(directory, 'dsh-title.json'), JSON.stringify({
    version:7, record:{identity:{cwd:project, createdAt:Date.now()}, rows:{title:{ver:1, seq, val:name}}},
  }));
  await title('Before rename', 1); await service.refreshSessionTitles();
  assert.equal(service.store.session(session.id)!.title, 'Before rename');
  await title('After rename', 2); await service.refreshSessionTitles();
  assert.equal(service.store.session(session.id)!.title, 'After rename');
});

test('late root attribution also migrates safely when the reader checkpoint must be rebuilt', async t => {
  const {service, sources, project} = await fixture(t, ['root-reader-rebuild']);
  const path = join(sources, 'rollout-root-reader-rebuild.jsonl');
  await writeFile(path, jsonl([meta('root-reader-rebuild', project), ...turn('execution', 1)]));
  await service.codex.flush(true);
  const identities = service.store.rows('SELECT id,sourceId FROM traces ORDER BY id');
  const directory = join(service.store.db.location()!, '..');
  service.store.db.exec('UPDATE codex_sources SET state=NULL');
  await service.stop();
  await appendFile(path, jsonl([
    row('event_msg', {type:'task_started', turn_id:'execution', root_turn_id:'actual-root'}, 10),
    row('event_msg', {type:'task_complete', turn_id:'execution'}, 11),
  ]));
  const reopened = new PluginService(directory, {codexRoots:[sources]});
  try {
    await reopened.codex.flush(true);
    assert.equal(reopened.store.row("SELECT captureStatus FROM codex_rounds WHERE rootTurnId='actual-root'")!.captureStatus, 'complete');
    assert.deepEqual(reopened.store.rows('SELECT id,sourceId FROM traces ORDER BY id'), identities);
  } finally { await reopened.stop(); }
});

test('old unresolved receipts wait for regular polling, but a fresh Hook wakes the reader immediately', async t => {
  const { service, sources, project } = await fixture(t, ['notices']);
  t.mock.timers.enable({apis:['Date'], now:Date.UTC(2026,1,1)});
  const path = join(sources,'rollout-notices.jsonl');
  await writeFile(path,jsonl([meta('notices',project), ...turn('first',1)]));
  const capture = service.codex;
  await capture.flush(true);
  const notify = (nativeTurnId:string) => capture.enqueue({agentType:'codex-cli',nativeSessionId:'notices',
    nativeTurnId,cwd:project,event:'trace-available',raw:{transcript_path:path,hook_event_name:'PostToolUse'}});
  const status = (id:string) => service.store.row('SELECT status FROM codex_receipts WHERE id=?',id)?.status;
  const old = notify('delayed');
  await capture.flush();
  assert.equal(status(old),'pending');
  assert.ok(service.store.row('SELECT error FROM codex_receipts WHERE id=?',old)?.error);
  await appendFile(path,jsonl(turn('second',10)));
  await capture.flush();
  assert.equal(service.store.rows('SELECT id FROM traces').length,2);
  const fresh = notify('second');
  await capture.flush();
  assert.equal(status(fresh),'processed');
  assert.equal(status(old),'pending');
  await appendFile(path,jsonl(turn('delayed',20)));
  t.mock.timers.tick(2000);
  await capture.flush();
  assert.equal(status(old),'processed');
  assert.equal(service.store.rows('SELECT id FROM traces').length,6);
});

test('background polling throttles only titles, leaving explicit refresh and capture immediate', async t => {
  const { service } = await fixture(t, []);
  t.mock.timers.enable({apis:['Date'], now:Date.UTC(2026,1,1)});
  const titles = t.mock.method(service,'refreshSessionTitles',async () => {});
  const reads = t.mock.method(service.codex,'flush',async () => false);
  await service['capture']();
  t.mock.timers.tick(29_999);
  await service['capture']();
  assert.equal(reads.mock.callCount(),2);
  assert.equal(titles.mock.callCount(),1);
  await service.refreshSessionTitles();
  assert.equal(titles.mock.callCount(),2);
  t.mock.timers.tick(1);
  await service['capture']();
  assert.equal(titles.mock.callCount(),3);
});

test('Codex checks native session ownership during selection and filters all records at the current window', async t => {
  const sessions = Array.from({ length: 4 }, (_, i) => 'same-dir-' + i);
  const { service, sources, project } = await fixture(t, sessions);
  const { store, codex } = service;
  const start = row('event_msg',{},10).timestamp;
  store.db.prepare('UPDATE agent_capture_periods SET startedAt=?').run(start);
  store.db.prepare('UPDATE capture_windows SET startedAt=?').run(start);
  for (const id of sessions) {
    await writeFile(join(sources,'rollout-' + id + '.jsonl'), jsonl([meta(id,project), ...turn(id+'-old',1), ...turn(id+'-at',9),
      ...Array.from({length:12},(_,j)=>turn(id+'-new-'+j,20+j*4)).flat()]));
  }
  const local = t.mock.method(store.memory,'local');
  const get = t.mock.method(store.memory,'get');
  const plan = await codex.plan(true);
  assert.equal(plan?.changedSnapshots.length,4);
  for (const source of plan!.changedSnapshots) {
    assert.equal(source.turns.length,13);
    assert.equal(source.turns[0]!.records[0]!.message.chat_time,start);
    assert.ok(source.turns.every(item=>item.records.every(record=>record.message.chat_time! >= start)));
  }
  // Each session is checked during selection and around the file read, never per message.
  assert.deepEqual(new Set(local.mock.calls.map(call => call.arguments[3])), new Set(sessions));
  assert.ok(local.mock.callCount() <= sessions.length * 3);
  assert.ok(get.mock.callCount() < 30);
  const scope = store.memory.resolve('codex-cli',project,true,sessions[0])!;
  store.unbind(scope.id,'A');
  assert.ok(await codex.plan(true));
});

test('incremental parsing keeps pending input and late turn corrections isolated from earlier checkpoints', async t => {
  const { sources, project } = await fixture(t, ['isolation']);
  const path = join(sources, 'rollout-isolation.jsonl');
  const prompt = row('response_item', { type: 'message', id: 'prompt', role: 'user', content: 'question' }, 1);
  await writeFile(path, jsonl([meta('isolation', project), prompt]));
  const pending = await readCodexRollout(path);
  const answer = { type: 'message', id: 'answer', role: 'assistant', content: 'answer' };
  await appendFile(path, jsonl([
    row('event_msg', { type: 'task_started', turn_id: 'local' }, 2),
    row('response_item', { type: 'function_call', name: 'spawn_agent', call_id: 'child', arguments: '{}' }, 3),
    { type: 'response_item', payload: answer, ordinal: 4 },
  ]));
  const prior = await readCodexRollout(path, pending.state);
  assert.equal(pending.state.parser.pending.length, 1);
  assert.equal(pending.state.parser.snapshot.turns.length, 0);
  assert.equal(prior.state.parser.pending.length, 0);
  const saved = structuredClone(prior.state);
  const mirror = row('event_msg', { type: 'item_completed', item: { ...answer, type: 'AgentMessage' } }, 5);
  await appendFile(path, jsonl([
    mirror,
    row('response_item', { type: 'function_call_output', call_id: 'child', output: '{"agent_id":"worker"}' }, 6),
    row('event_msg', { type: 'task_complete', turn_id: 'local', root_turn_id: 'root' }, 7),
  ]) + 'invalid-json\n');
  const next = await readCodexRollout(path, prior.state);
  assert.deepEqual(prior.state, saved);
  const old = prior.state.parser.snapshot.turns[0]!, updated = next.state.parser.snapshot.turns[0]!;
  assert.equal(old.expectedChildren[0]!.status, 'pending');
  assert.equal(updated.expectedChildren[0]!.agentId, 'worker');
  assert.equal(old.records[2]!.message.chat_time, undefined);
  assert.equal(updated.records[2]!.message.chat_time, mirror.timestamp);
  assert.ok(updated.records.every(record => record.rootTurnId === 'root'));
  assert.deepEqual(updated.gaps, ['invalid_json:9']);
  assert.equal(updated.records[0]!.message.chat_time, prompt.timestamp);
  assert.equal(updated.records[1]!.message.tool_calls, old.records[1]!.message.tool_calls);
});

test('an append skips serializing unchanged turns and still detects a correction to an earlier answer', async t => {
  const { service, sources, project } = await fixture(t, ['compare']);
  const path = join(sources, 'rollout-compare.jsonl');
  await writeFile(path, jsonl([meta('compare', project), ...turn('stable', 1), ...turn('revised', 5)]));
  await service.codex.flush(true);
  await appendFile(path, jsonl([
    row('response_item', { type: 'message', id: 'revised-a', role: 'assistant', content: 'corrected' }, 9),
    ...turn('new', 10),
  ]));
  const stringify = t.mock.method(JSON, 'stringify');
  const plan = await service.codex.plan(true);
  stringify.mock.restore();
  assert.deepEqual(plan?.changedSnapshots[0]?.turns.map(item => item.nativeTurnId), ['revised', 'new']);
  assert.equal(plan?.changedSnapshots[0]?.turns[0]?.records[1]?.message.content, 'corrected');
  assert.ok(!stringify.mock.calls.some(call => call.arguments[0]?.nativeTurnId === 'stable'));
});

test('Codex resumes an older checkpoint without copying reasoning into new rounds or retrying an accepted answer', async t => {
  const {service,sources,project}=await fixture(t, ['filtered'], true);
  const {store,deliveries}=service;
  store.db.exec("UPDATE bindings SET boundAt='2025-01-01T00:00:00.000Z',captureStartsAt='2025-01-01T00:00:00.000Z'");
  const path=join(sources,'rollout-filter.jsonl');
  await writeFile(path,jsonl([meta('filtered',project),...turn('first',1)]));
  await service.codex.flush(true);
  deliveries.queueLive();
  const original=deliveries.nextPending()!;
  deliveries.update(original,{status:'accepted',attempts:1,taskId:'first'});
  const checkpoint=JSON.parse(String(store.row('SELECT state FROM codex_sources WHERE path=?',path)!.state));
  const old=checkpoint.parser.snapshot.turns[0];
  const reasoning={type:'reasoning',summary:[{type:'summary_text',text:'PRIVATE_REASONING_MARKER'}]};
  old.records.push({...old.records[1],sourceId:'legacy-reasoning',raw:row('response_item',reasoning,3),
    message:{role:'assistant',channel:'analysis',content:[{type:'reasoning',text:'PRIVATE_REASONING_MARKER'}]}});
  store.db.prepare("UPDATE codex_sources SET state=?,updatedAt='2026-01-02' WHERE path=?").run(JSON.stringify(checkpoint),path);
  await appendFile(path,jsonl([
    row('event_msg',{type:'task_started',turn_id:'next'},5),
    row('response_item',{type:'message',role:'user',id:'q',content:'next'},6),
    row('response_item',reasoning,7),
    row('response_item',{type:'message',role:'assistant',phase:'commentary',id:'p',content:'working'},8),
    row('response_item',{type:'message',role:'assistant',phase:'final_answer',id:'a',content:'done'},9),
    row('event_msg',{type:'task_complete',turn_id:'next'},10),
  ]));
  for(let i=0;i<2;i++){ await service.codex.flush(true); deliveries.queueLive(); }
  const session=store.row("SELECT id FROM sessions WHERE nativeSessionId='filtered'")!;
  const detail=store.sessionDetail(String(session.id),1,10,'turn');
  assert.equal(detail.total,2);
  assert.doesNotMatch(JSON.stringify([detail,store.rows('SELECT state FROM codex_sources'),store.rows('SELECT raw,message FROM traces')]),/PRIVATE_REASONING_MARKER/);
  assert.equal(store.row('SELECT messages FROM batches WHERE id=?',original.batchId)?.messages,original.messages);
  const pending=deliveries.pending().flatMap(batch=>JSON.parse(batch.messages));
  assert.deepEqual(pending.map(m=>[m.content,m.chat_time]),['next','working','done'].map((text,i)=>[text,row('',{},[6,8,9][i]!).timestamp]));
});

for (const status of ['accepted','sending','blocked'] as const) test('Codex reader upgrade preserves ' + status + ' receipts during live and history replay',async t => {
  const {service,sources,project,scopeId}=await fixture(t,['receipt'],true);
  const {store,deliveries}=service;
  store.db.exec("UPDATE bindings SET boundAt='2025-01-01T00:00:00.000Z',captureStartsAt='2025-01-01T00:00:00.000Z'");
  const path=join(sources,'rollout-receipt.jsonl');
  await writeFile(path,jsonl([meta('receipt',project),...turn('task',1)]));
  await service.codex.flush(true);
  deliveries.queueLive();
  const original=deliveries.nextPending()!;
  deliveries.update(original,{status:'sending',attempts:1});
  if(status!=='sending') deliveries.update(original,{status,attempts:1});
  const receipt=()=>store.rows('SELECT batchId,status,attempts,acceptanceUnknown FROM batch_deliveries');
  const frozen=receipt();
  assert.equal(frozen[0]!.acceptanceUnknown,status==='accepted'?0:1);
  store.db.exec("UPDATE codex_sources SET state=json_set(state,'$.version',12),updatedAt='2026-01-02'");
  await appendFile(path,jsonl([row('response_item',{type:'function_call_output',name:'browser_tabs',namespace:'agent',id:'o',output:'PRIVATE'},5)]));
  for(let i=0;i<3;i++){await service.codex.flush(true); deliveries.queueLive();}
  store.db.exec("UPDATE bindings SET boundAt='2026-01-02T00:00:00.000Z'");
  const cutoff=row('',{},6).timestamp;
  const selection=await service.history.selectTurns(scopeId,row('',{},0).timestamp,cutoff,5);
  const history=await service.history.materializeSelected(scopeId,selection.turns,cutoff);
  assert.equal(history.records.length,2);
  assert.deepEqual([...deliveries.sessionHistoryBatches(scopeId,'A','receipt',history.records)].filter(id=>typeof id==='string'),[]);
  assert.deepEqual(receipt(),frozen);
  assert.equal(store.row('SELECT messages FROM batches WHERE id=?',original.batchId)!.messages,original.messages);
  store.unbind(scopeId,'A');
  await service.codex.flush(true);
  deliveries.queueLive();
  assert.equal(deliveries.pending().length,0);
});

for (const existing of [false, true]) test(`filtered Codex rollout persists a reusable checkpoint with ${existing ? 'a NULL' : 'no'} prior row`, async t => {
  const { service, sources, project } = await fixture(t, ['filtered']);
  const path = join(sources, 'rollout-filtered.jsonl');
  const content = jsonl([meta('filtered', project), ...turn('old', 1, 'FILTERED_BODY')]);
  await writeFile(path, content);
  service.store.db.prepare('UPDATE agent_capture_periods SET startedAt=?').run(row('', {}, 10).timestamp);
  if (existing) service.store.db.prepare('INSERT INTO codex_sources(path,nativeSessionId,updatedAt) VALUES(?,?,?)')
    .run(path, 'filtered', '2026-01-01T00:00:11.000Z');
  await service.codex.flush(true);
  const query = 'SELECT state,updatedAt FROM codex_sources WHERE path=?';
  const saved = service.store.row(query, path);
  assert.ok(saved?.state);
  assert.doesNotMatch(String(saved.state), /FILTERED_BODY/);
  const state = JSON.parse(String(saved.state));
  assert.equal(state.byteOffset, Buffer.byteLength(content));
  await readCodexRollout(path, state, undefined, () => assert.fail('reread filtered bytes'));
  await service.codex.flush(true);
  assert.deepEqual(service.store.row(query, path), saved);
  await service.stop();
  const next = new PluginService(join(sources, '..', 'data'), {codexRoots:[sources]});
  t.after(() => next.stop());
  await next.codex.flush(true);
  assert.deepEqual(next.store.row(query, path), saved);
  assert.equal(next.store.row('SELECT 1 FROM codex_rounds'), undefined);
  assert.equal(next.store.row('SELECT 1 FROM traces'), undefined);
  assert.equal(next.store.row('SELECT 1 FROM batches'), undefined);
  const apply = t.mock.method(next.store.codex, 'apply');
  await appendFile(path, jsonl(turn('new', 20)));
  await next.codex.flush(true);
  assert.equal(apply.mock.callCount(), 1, 'empty boundaries must not schedule historical rounds');
  await next.codex.flush(true);
  assert.deepEqual(next.store.rows('SELECT message FROM traces ORDER BY id').map(r => JSON.parse(String(r.message)).chat_time),
    [21, 22].map(n => row('', {}, n).timestamp));
});

test('an initialization-only checkpoint still permits a first prompt reservation after restart', async t => {
  const { service, sources, project } = await fixture(t, ['init']);
  const path = join(sources, 'rollout-init.jsonl');
  await writeFile(path, jsonl([meta('init', project)]));
  await service.codex.flush(true);
  assert.ok(service.store.row('SELECT state FROM codex_sources WHERE path=?', path)?.state);
  assert.equal(service.store.row('SELECT 1 FROM sessions'), undefined);
  await service.stop();
  const next = new PluginService(join(sources, '..', 'data'), {codexRoots:[sources]});
  t.after(() => next.stop());
  const context = await next.codex.context({agentType:'codex-cli', nativeSessionId:'init', nativeTurnId:'first',
    event:'turn-start', cwd:project, raw:{transcript_path:path}});
  assert.ok(context);
  assert.equal(next.store.row('SELECT 1 FROM traces'), undefined);
  await appendFile(path, jsonl(turn('first', 1)));
  await next.codex.flush(true);
  assert.deepEqual(next.store.contextForCodex('init','first'), context);
  assert.equal(next.store.rows('SELECT id FROM traces').length, 2);
});

test('a targeted Codex Hook does not postpone a due poll for another session', async t => {
  const { service: { codex, store }, sources, project } = await fixture(t, ['hook', 'poll']);
  t.mock.timers.enable({apis: ['Date'], now: Date.UTC(2026, 1, 1)});
  const path = join(sources, 'rollout-hook.jsonl');
  await writeFile(path, jsonl([meta('hook', project), ...turn('first', 1)]));
  await codex.flush(true);
  t.mock.timers.tick(1500);
  await writeFile(join(sources, 'rollout-poll.jsonl'), jsonl([meta('poll', project), ...turn('other', 1)]));
  await appendFile(path, jsonl(turn('notify', 10)));
  codex.enqueue({agentType:'codex-cli', nativeSessionId:'hook', nativeTurnId:'notify',
    cwd:project, event:'trace-available', raw:{transcript_path:path}});
  await codex.flush();
  assert.equal(store.rows('SELECT * FROM codex_rounds').length, 2);
  t.mock.timers.tick(500);
  await codex.flush();
  assert.ok(store.row("SELECT 1 FROM codex_rounds WHERE rootTurnId='other'"));
});

test('Codex discovers new and appended rollouts between historical commits without a Hook', async t => {
  const { service: { codex, store }, sources, project } = await fixture(t, ['old','append','new']);
  t.mock.timers.enable({apis: ['Date'], now: Date.UTC(2026, 1, 1)});
  const active = join(sources, 'rollout-append.jsonl');
  await writeFile(active, jsonl([meta('append', project), ...turn('first', 1)]));
  await codex.flush(true);
  await writeFile(join(sources, 'rollout-old.jsonl'), jsonl([meta('old', project), ...turn('before', 1), ...turn('after', 10)]));
  const apply = store.codex.apply.bind(store.codex);
  const order: string[] = [];
  t.mock.method(store.codex, 'apply', (...args: Parameters<typeof apply>) => {
    const result = apply(...args);
    order.push(...result.rootIds);
    if (order.length === 2) t.mock.timers.tick(2100); // A slow incremental pass must still resume history.
    if (order.length === 1) {
      appendFileSync(active, jsonl(turn('appended', 10)));
      writeFileSync(join(sources, 'rollout-new.jsonl'), jsonl([meta('new', project), ...turn('new-turn', 1)]));
      t.mock.timers.tick(2100);
    }
    return result;
  });
  await codex.flush(true);
  await codex.flush(true);
  assert.deepEqual(order, ['before', 'appended', 'new-turn', 'after']);
  assert.equal(store.rows('SELECT id FROM traces').length, 10);
});

test('Codex splits a long discovery at session boundaries and finishes every checkpoint', async t => {
  const ids = Array.from({length: 40}, (_, i) => 'session-' + i);
  const { service: { codex, store }, sources, project } = await fixture(t, ids);
  for (const id of ids) await writeFile(join(sources, 'rollout-' + id + '.jsonl'), jsonl([meta(id, project), ...turn(id, 1)]));
  // Its parent sorts first, but the child sorts past the first batch boundary.
  const child = row('session_meta', {id:'child', cwd:project, parent_thread_id:ids[0],
    source:{subagent:{thread_spawn:{parent_thread_id:ids[0]}}}}, 0);
  const start = row('event_msg', {type:'task_started', turn_id:'child-turn', root_turn_id:ids[0]}, 1);
  await writeFile(join(sources, 'rollout-z-child.jsonl'), jsonl([child, start, ...turn('child-turn', 1).slice(1)]));
  const worker = t.mock.method(codex as unknown as {read: typeof codex.plan}, 'read');
  const apply = t.mock.method(store.codex, 'apply');
  await codex.flush(true);
  assert.ok(worker.mock.callCount() > 1);
  assert.equal(apply.mock.callCount(), ids.length);
  assert.equal(store.row('SELECT count(*) n FROM codex_sources WHERE state IS NOT NULL')?.n, ids.length + 1);
  assert.equal(store.row('SELECT count(*) n FROM traces')?.n, (ids.length + 1) * 2);
});

test('a due Codex poll joining a running Hook still scans unrelated sessions', async t => {
  const { service: { codex, store }, sources, project } = await fixture(t, ['hook', 'other']);
  const path = join(sources, 'rollout-hook.jsonl');
  await writeFile(path, jsonl([meta('hook', project), ...turn('first', 1)]));
  await codex.sessionDirectory('hook');
  await writeFile(join(sources, 'rollout-other.jsonl'), jsonl([meta('other', project), ...turn('other', 1)]));
  codex.enqueue({agentType:'codex-cli', nativeSessionId:'hook', nativeTurnId:'first',
    cwd:project, event:'trace-available', raw:{transcript_path:path}});
  const hook = codex.flush(false, 'hook');
  assert.ok(codex.pendingFlush);
  await Promise.all([hook, codex.flush()]);
  assert.ok(store.row("SELECT 1 FROM codex_rounds WHERE rootTurnId='other'"));
});

test('an append to a partially committed rollout preserves all roots and its final checkpoint', async t => {
  const { service: { codex, store }, sources, project } = await fixture(t, ['same']);
  t.mock.timers.enable({apis: ['Date'], now: Date.UTC(2026, 1, 1)});
  const path = join(sources, 'rollout-same.jsonl');
  await writeFile(path, jsonl([meta('same', project), ...turn('first', 1)]));
  await codex.flush(true);
  await appendFile(path, jsonl([...turn('before', 5), ...turn('after', 10)]));
  const apply = store.codex.apply.bind(store.codex);
  const order: string[] = [];
  t.mock.method(store.codex, 'apply', (...args: Parameters<typeof apply>) => {
    const result = apply(...args);
    order.push(...result.rootIds);
    if (order.length === 1) {
      appendFileSync(path, jsonl(turn('latest', 15)));
      t.mock.timers.tick(2100);
    }
    return result;
  });
  await codex.flush(true);
  assert.equal(store.rows('SELECT id FROM traces').length, 8);
  await codex.flush(true);
  assert.deepEqual(order, ['before', 'after', 'latest']);
});
