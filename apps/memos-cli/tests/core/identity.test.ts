import test from 'node:test';
import assert from 'node:assert/strict';
import { existsSync, mkdtempSync, rmSync, statSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createHmac } from 'node:crypto';
import { codexProject, Store, seedLegacyBatch } from '../helpers/configured-service.ts';
import { Configuration } from '../../src/config/config.ts';
import { Deliveries } from '../../src/storage/deliveries.ts';
import { parseCodexRollout } from '../../src/adapters/codex-cli/rollout.ts';
import { CodexCapture } from '../../src/server/codex-capture.ts';
import { sourceMessageId, filterUploadTraces } from '../../src/storage/upload-filter.ts';
import { normalizeTaskTrace } from '../../src/adapters/_shared/task-trace.ts';
import { type Message, type TraceInput } from '../../src/adapters/types.ts';
import { DatabaseSync } from 'node:sqlite';
import { Store as ProductionStore } from '../../src/storage/store.ts';
import { repairRejectedMessageIds } from '../../src/storage/repair-message-ids.ts';
import { InternalIds } from '../../src/storage/internal-ids.ts';

// internal-ids
{
  test('new and upgraded ID tables keep only the primary key and preserve native IDs and pruning cursors', t => {
    const db = new DatabaseSync(':memory:');
    t.after(() => db.close());
    const indexes = () => db.prepare("PRAGMA index_list(internal_id_values)").all().map(row => row.origin);
    const mappings = () => db.prepare('SELECT rowid,* FROM internal_id_values ORDER BY rowid').all();
    const ids = new InternalIds(db, true);
    assert.deepEqual(indexes(), ['pk']);
    db.exec(`DROP TABLE internal_id_values;
      CREATE TABLE internal_id_values(kind TEXT NOT NULL, key TEXT NOT NULL, originalValue TEXT NOT NULL,
        PRIMARY KEY(kind,key), UNIQUE(kind,originalValue))`);
    const kinds = ['source', 'turn', 'connection'] as const;
    const value = 'codex:v2:' + 'x'.repeat(100);
    const keys = kinds.map(kind => ids.remember(kind, value));
    db.exec('UPDATE internal_id_values SET rowid=42 WHERE rowid=3');
    const before = mappings();
    assert.equal(new InternalIds(db, false).original('source', keys[0]!), value);
    assert.equal(indexes().length, 2);
    const upgraded = new InternalIds(db, true);
    // A failed rebuild must leave the old table usable and retryable.
    db.exec('CREATE TABLE internal_id_values_new(blocked)');
    upgraded.migrate(':memory:');
    assert.equal(db.isTransaction, false);
    assert.deepEqual(mappings(), before);
    assert.equal(indexes().length, 2);
    db.exec('DROP TABLE internal_id_values_new');
    upgraded.migrate(':memory:');
    assert.deepEqual(indexes(), ['pk']);
    kinds.forEach((kind, i) => {
      assert.equal(upgraded.remember(kind, value), keys[i]);
      assert.equal(upgraded.original(kind, keys[i]!), value);
    });
    const version = db.prepare('PRAGMA schema_version').get();
    upgraded.migrate(':memory:');
    assert.deepEqual(db.prepare('PRAGMA schema_version').get(), version);
    assert.deepEqual(mappings(), before);
  });

  function fixture(t: test.TestContext) {
    const home = mkdtempSync(join(tmpdir(), 'pm-internal-ids-'));
    const config = new Configuration(home, { home, env: {} });
    config.update({ baseUrl: 'https://example.invalid/' + 'project/'.repeat(20), apiKey: 'fixture-key' });
    const path = join(home, 'memory.sqlite');
    let store = new Store(path, config, home);
    t.after(() => { store.close(); rmSync(home, { recursive: true, force: true }); });
    const { scopeId } = store.bindProject('Project', '/project', 'space', config.value.baseUrl, 'qwen-code');
    const session = store.registerSession({ agentType: 'qwen-code', nativeSessionId: 'native', cwd: '/project' });
    return { home, config, path, scopeId, session,
      get store() { return store; },
      reopen() { store.close(); store = new Store(path, config, home); },
    };
  }

  test('migration retains existing Space bindings and frozen batches across all connection references', t => {
    const f = fixture(t);
    const time = new Date(Date.now() + 1000).toISOString();
    f.store.startTurn(f.session.id, 'turn');
    f.store.capture(f.session.id, [{ sourceId: 'source', raw: { timestamp: time }, message: { role: 'user', content: 'existing fact', chat_time: time } }]);
    seedLegacyBatch(f.store, f.session.id, 'turn');
    const old = JSON.stringify(['engineering', f.config.value.baseUrl.replace(/\/+$/, ''), '',
      createHmac('sha256', f.config.value.installationId).update(JSON.stringify([f.config.value.authMode, f.config.value.apiKey, f.config.value.userId])).digest('hex')]);
    const tables = ['bindings', 'batches', 'space_domains', 'create_space_boundaries', 'project_overviews'];
    f.store.setSpaceDomains(f.config.value.baseUrl, 'space', ['domain']);
    f.store.ensureProjectOverview(f.scopeId, 'space');
    const boundAt = String(f.store.row('SELECT boundAt FROM bindings')!.boundAt);
    assert.equal(f.store.saveProjectOverview(f.scopeId, f.store.connectionId(), 'space', boundAt, 'overview'), true);
    const deliveries = new Deliveries(f.store);
    deliveries.queueLive();
    assert.equal(f.store.rows('SELECT * FROM batch_deliveries').length, 1);
    f.store.creation.markBinding(f.scopeId, 'space', f.config.value.baseUrl);
    tables.push('batch_deliveries');
    for (const table of tables) f.store.db.prepare(`UPDATE ${table} SET connectionId=?`).run(old);
    const receipts = f.store.rows('SELECT batchId,spaceId,status,attempts,taskId FROM batch_deliveries');
    const binding = f.store.db.prepare('SELECT objectId,spaceId,baseUrl,status,boundAt FROM bindings').all();
    const messages = f.store.db.prepare('SELECT messages FROM batches').all();
    f.reopen();
    assert.deepEqual(f.store.db.prepare('SELECT objectId,spaceId,baseUrl,status,boundAt FROM bindings').all(), binding);
    assert.deepEqual(f.store.db.prepare('SELECT messages FROM batches').all(), messages);
    for (const table of tables) {
      const row = f.store.db.prepare(`SELECT MAX(length(connectionId)) AS n FROM ${table}`).get();
      assert.ok(row?.n == null || Number(row.n) <= 60, table);
    }
    assert.equal(f.store.matchesConnection(f.store.binding(f.scopeId)!.connectionId), true);
    assert.deepEqual(f.store.rows('SELECT batchId,spaceId,status,attempts,taskId FROM batch_deliveries'), receipts);
    assert.deepEqual(f.store.spaceDomains(f.config.value.baseUrl, 'space'), ['domain']);
    assert.equal(f.store.projectOverview(f.scopeId, 'space')?.content, 'overview');
    assert.ok(existsSync(f.path + '.before-internal-ids-v1.sqlite'));
    assert.equal(new Deliveries(f.store).pending().length, 1);
    f.config.update({ apiKey: 'other-account' });
    assert.equal(f.store.matchesConnection(f.store.binding(f.scopeId)!.connectionId), false);
    assert.equal(new Deliveries(f.store).pending().length, 0);
  });

  test('legacy source and turn migration preserves native replay, Codex JSON parsing and upload identities', t => {
    const f = fixture(t), native = 'codex-session-' + 's'.repeat(80), key = 'codex-turn-' + 't'.repeat(80);
    const nativeProject = codexProject(f.store, '/project', [native]);
    f.store.bindProject('Project', '/project', 'space', f.config.value.baseUrl, 'codex-cli', '', false, nativeProject);
    const rows = [
      { type: 'session_meta', payload: { id: native, cwd: '/project', source: 'cli' } },
      { type: 'event_msg', payload: { type: 'task_started', turn_id: key } },
      { type: 'response_item', payload: { type: 'message', id: 'u'.repeat(100), role: 'user', content: 'question' } },
      { type: 'event_msg', payload: { type: 'item_completed', item: { type: 'CommandExecution', id: 'command', command: 'pwd', aggregated_output: '/project' } } },
      { type: 'response_item', payload: { type: 'message', id: 'a'.repeat(100), role: 'assistant', content: 'answer', phase: 'final_answer' } },
      { type: 'event_msg', payload: { type: 'task_complete', turn_id: key } },
    ].map((row, index) => ({ ...row, timestamp: new Date(Date.now() + 1000 + index).toISOString() }));
    const snapshot = parseCodexRollout(rows.map(row => JSON.stringify(row)).join('\n'), '/rollout.jsonl');
    f.store.codex.apply([snapshot], { requireBinding: true });
    const before = f.store.codex.orderedRoundRecords(String(f.store.row('SELECT conversationId FROM codex_rounds')!.conversationId));
    assert.equal(before.length, 4);
    assert.deepEqual(before.map(row => row.message.role), ['user', 'assistant', 'tool', 'assistant']);
    const messageIds = before.map(row => sourceMessageId(row));
    // Recreate the old on-disk representation, then exercise a real restart migration.
    for (const table of ['traces', 'codex_event_meta', 'codex_event_sources']) {
      for (const row of f.store.rows(`SELECT rowid AS row,sourceId FROM ${table}`)) {
        f.store.db.prepare(`UPDATE ${table} SET sourceId=? WHERE rowid=?`).run(String(row.sourceId), Number(row.row));
      }
    }
    for (const row of f.store.rows('SELECT id,nativeKey FROM turns')) {
      f.store.db.prepare('UPDATE turns SET nativeKey=? WHERE id=?').run(String(row.nativeKey), String(row.id));
    }
    f.store.db.exec('DELETE FROM internal_id_values');
    f.reopen();
    for (const [table, column] of [['traces', 'sourceId'], ['codex_event_meta', 'sourceId'], ['codex_event_sources', 'sourceId'], ['turns', 'nativeKey']]) {
      assert.ok(Number(f.store.db.prepare(`SELECT max(length(${column})) AS n FROM ${table}`).get()!.n) <= 60, table);
    }
    const capture = new CodexCapture(f.store);
    const restored = (capture as any).capturedSnapshot('/rollout.jsonl');
    capture.close();
    assert.deepEqual(restored.turns[0].records.map((row: any) => row.sourceId), snapshot.turns[0]!.records.map(row => row.sourceId));
    f.store.codex.apply([snapshot], { requireBinding: true });
    const after = f.store.codex.orderedRoundRecords(String(f.store.row('SELECT conversationId FROM codex_rounds')!.conversationId));
    assert.deepEqual(after.map(row => row.id), before.map(row => row.id));
    assert.deepEqual(after.map(row => sourceMessageId(row)), messageIds);
    assert.deepEqual(after.map(row => row.message.chat_time), before.map(row => row.message.chat_time));
    f.reopen();
    assert.equal(f.store.rows('SELECT * FROM traces').length, 4);
  });
}

// message-identity
{
  const timestamp = '2026-01-01T00:00:00.000Z';
  const project = (agent: string, records: TraceInput[]) => filterUploadTraces(records
    .map(record => normalizeTaskTrace(agent, record)).filter(record => record !== undefined)
    .map(record => ({ ...record, nativeSessionId: 'native' }))).map(row => row.message!);
  function unique(messages: Message[]) {
    assert.ok(messages.every(message => typeof message.id === 'string' && message.id.length));
    assert.equal(new Set(messages.map(message => message.id)).size, messages.length);
  }

  test('the remaining adapter message and execution formats preserve unique ids and tool association', () => {
    const normal: TraceInput[] = [
      { sourceId: 'answer', raw: { type: 'assistant', uuid: 'native-answer', message: { role: 'assistant', content: [
        { type: 'text', text: 'checking' }, { type: 'tool_use', id: 'call', name: 'bash', input: { command: 'pwd' } },
      ] } } },
      { sourceId: 'result', raw: { type: 'user', uuid: 'native-result', message: { role: 'user', content: [{ type: 'tool_result', tool_use_id: 'call', content: 'ok' }] } } },
    ];
    const fixtures: Record<string, TraceInput[]> = {};
    for (const agent of ['claude-code', 'grok-build', 'qwen-code', 'factory-droid', 'zcode', 'trae', 'antigravity-cli', 'devin-cli', 'deepagents-dcode', 'codebuddy-cli', 'cline-cli']) fixtures[agent] = normal;
    for (const agent of ['pi', 'prime-agent']) fixtures[agent] = [
      { sourceId: 'entry:a', raw: { type: 'message', id: 'entry-a', message: { role: 'assistant', content: [{ type: 'toolCall', id: 'call', name: 'bash', arguments: {} }] } } },
      { sourceId: 'entry:r', raw: { type: 'message', id: 'entry-r', message: { role: 'toolResult', toolCallId: 'call', content: 'ok' } } },
    ];
    fixtures.workbuddy = [
      { sourceId: 'start', raw: { type: 'function_call', id: 'source-call', callId: 'call', name: 'bash', arguments: {} } },
      { sourceId: 'end', raw: { type: 'function_call_result', id: 'source-result', callId: 'call', output: 'ok' } },
    ];
    fixtures['kimi-code'] = [
      { sourceId: 'start', raw: { type: 'tool.call.started', toolCallId: 'call', name: 'bash', arguments: {} } },
      { sourceId: 'end', raw: { type: 'tool.result', toolCallId: 'call', result: 'ok' } },
    ];
    fixtures['deepseek-harness'] = [
      { sourceId: 'event:1', raw: { type: 'tool/call', data: { callId: 'call', name: 'bash', arguments: {} } } },
      { sourceId: 'event:2', raw: { type: 'tool/result', data: { message: { id: 'native-result', role: 'tool', tool_call_id: 'call', content: 'ok' } } } },
    ];
    assert.equal(Object.keys(fixtures).length, 16);
    for (const [agent, records] of Object.entries(fixtures)) {
      const messages = project(agent, records); assert.ok(messages.length >= 2, agent); unique(messages);
      assert.equal(messages.find(message => message.role === 'tool')!.tool_call_id, 'call', agent);
      assert.deepEqual(project(agent, records), messages, agent);
    }
  });

  test('new SQLite message IDs and upload fragments stay within 42 characters without rewriting old rows', async () => {
    const { Store } = await import('../helpers/configured-service.ts');
    const { sourceMessageId } = await import('../../src/storage/upload-filter.ts');
    const { splitUploadRows, restoreUploadFragments } = await import('../../src/cloud/upload-capacity.ts');
    const store = new Store(':memory:');
    try {
      store.bindProject('Project', '/project', 'space', 'http://fixture', 'qwen-code');
      const session = store.registerSession({ agentType: 'qwen-code', nativeSessionId: 'native', cwd: '/project' });
      const legacy = store.registerSession({ agentType: 'qwen-code', nativeSessionId: 'legacy', cwd: '/project' });
      const oldMessage = { role: 'user', content: 'old row', id: 'old-'.repeat(30) };
      store.db.prepare('INSERT INTO traces(sessionId,sourceId,raw,message,createdAt) VALUES(?,?,?,?,?)')
        .run(legacy.id, 'legacy-source', '{}', JSON.stringify(oldMessage), timestamp);
      store.startTurn(session.id, 'turn');
      const chatTime = new Date(Date.now() + 1000).toISOString();
      const boundary = 'b'.repeat(42), commonPrefix = 'native-'.repeat(20);
      const incoming = [boundary, commonPrefix + 'first', commonPrefix + 'second'].map((id, index) => ({
        sourceId: 'source-' + index, raw: { timestamp: chatTime }, message: { id, role: 'user', content: '正文正文正文', chat_time: chatTime },
      }));
      const before = structuredClone(incoming);
      store.capture(session.id, incoming);
      store.capture(session.id, incoming);
      const local = store.rows('SELECT message FROM traces WHERE sessionId=? ORDER BY id', session.id).map(row => JSON.parse(String(row.message)));
      assert.equal(local.length, 3);
      assert.equal(local[0].id, boundary);
      assert.ok(local.every(message => message.id.length <= 42));
      assert.equal(new Set(local.map(message => message.id)).size, 3);
      assert.deepEqual(incoming, before);
      assert.deepEqual(local.map(message => message.chat_time), [chatTime, chatTime, chatTime]);
      assert.equal(store.row('SELECT message FROM traces WHERE sessionId=?', legacy.id)?.message, JSON.stringify(oldMessage));
      seedLegacyBatch(store, session.id, 'turn');
      assert.ok(store.batches().flatMap(batch => batch.messages).every(message => String(message.id).length <= 42));
      const generated = sourceMessageId({ nativeSessionId: 'native', sourceId: 'generated' });
      assert.equal(generated?.length, 42);
      assert.equal(sourceMessageId({ nativeSessionId: 'native', sourceId: 'generated' }), generated);
      const fragments = splitUploadRows([{ message: local[1] }], { limit: 2, tokens: rows => rows.reduce((n, row) => n + String(row.content).length, 0) }).flat().map(row => row.message);
      assert.ok(fragments.length > 1);
      assert.ok(fragments.every(message => String(message.id).length <= 42));
      assert.equal(new Set(fragments.map(message => message.id)).size, fragments.length);
      assert.deepEqual(restoreUploadFragments(fragments), [local[1]]);
    } finally { store.close(); }
  });
}

// message-identity-receipts
{
  for (const receiptId of ['execution', 'unrelated']) test(`legacy receipt ${receiptId} covers only its proven source identity after normalization`, () => {
      const store = new Store(':memory:');
      try {
          const deliveries = new Deliveries(store), baseUrl = 'http://fixture';
          const nativeProject = codexProject(store, '/project', ['native']);
          const project = store.bindProject('Project', '/project', 'space', baseUrl, 'codex-cli', '', false, nativeProject);
          const session = store.registerSession({ agentType: 'codex-cli', nativeSessionId: 'native', cwd: '/project' });
          store.startTurn(session.id, 'turn');
          const message = { role: 'assistant', id: 'execution', content: '', chat_time: new Date(Date.now() + 1000).toISOString(),
              tool_calls: [{ id: 'execution', type: 'function', function: { name: 'bash', arguments: '{}' } }] };
          const raw = { type: 'event_msg', timestamp: message.chat_time,
              payload: { type: 'item_completed', item: { type: 'CommandExecution' } }, message };
          const sourceId = 'codex:native:turn:tool-call:execution';
          store.capture(session.id, [{ sourceId, raw, message }]); seedLegacyBatch(store, session.id, 'turn');
          const batch = store.batches()[0]!, trace = store.row('SELECT id FROM traces')!;
          store.db.prepare('UPDATE traces SET raw=?,message=? WHERE id=?').run(JSON.stringify(raw), JSON.stringify(message), Number(trace.id));
          store.db.prepare("UPDATE batches SET messages=?,status='completed',uploaded=1,attempts=1,taskId='accepted' WHERE id=?").run(JSON.stringify([{ ...message, id: receiptId }]), batch.id);
          store.db.prepare('INSERT INTO batch_traces VALUES(?,?)').run(batch.id, Number(trace.id));
          store.db.prepare("INSERT INTO batch_deliveries(batchId,baseUrl,connectionId,spaceId,kind,status,attempts,taskId) VALUES(?,?,?,?,?,'completed',1,'accepted')")
              .run(batch.id, baseUrl, batch.connectionId, 'space', 'live');
          const before = store.rows('SELECT * FROM batches');
          store.db.prepare('UPDATE bindings SET boundAt=? WHERE objectId=?').run(new Date(Date.now() + 2000).toISOString(), project.scopeId);
          const added = [...deliveries.sessionHistoryBatches(project.scopeId, 'space', 'native', [{ nativeSessionId: 'native', sourceId }])];
          if (receiptId === 'execution') assert.deepEqual(store.rows('SELECT * FROM batches'), before);
          else assert.equal(store.batches().length, 2);
          assert.equal(added.length, receiptId === 'execution' ? 0 : 1);
      } finally { store.close(); }
  });
}

// repair-message-ids
{
  const error = 'MemOS add/message HTTP 409: message IDs must be unique in a request';
  function fixture(t: import('node:test').TestContext) {
    const directory = mkdtempSync(join(tmpdir(), 'pm-repair-ids-')), path = join(directory, 'memory.sqlite');
    const store = new ProductionStore(path); new Deliveries(store);
    t.after(() => { store.close(); rmSync(directory, { recursive: true, force: true }); });
    const session = store.registerSession({ agentType: 'codex-cli', nativeSessionId: 'native', cwd: '/project' });
    store.startTurn(session.id, 'turn');
    store.capture(session.id, [
      { sourceId: 'codex:native:turn:tool-call:execution', raw: { type: 'event_msg', payload: { type: 'item_completed', item: { type: 'CommandExecution', id: 'execution' } } }, message: { role: 'assistant', content: '', tool_calls: [{ id: 'execution', type: 'function', function: { name: 'exec_command', arguments: '{"command":"pwd"}' } }] } },
      { sourceId: 'codex:native:turn:tool-result:execution', raw: { type: 'event_msg', payload: { type: 'item_completed', item: { type: 'CommandExecution', id: 'execution' } } }, message: { role: 'tool', content: '/project', tool_call_id: 'execution' } },
    ]);
    seedLegacyBatch(store, session.id, 'turn');
    const batch = store.batches()[0]!;
    // Reconstruct the old frozen request and canonical rows, before the fix.
    const messages = batch.messages.map(message => ({ ...message, id: 'execution' }));
    store.db.prepare("UPDATE batches SET messages=?,status='failed',attempts=1,error=? WHERE id=?").run(JSON.stringify(messages), error, batch.id);
    for (const row of store.rows('SELECT id,message FROM traces')) {
      store.db.prepare('UPDATE traces SET message=? WHERE id=?').run(JSON.stringify({ ...JSON.parse(String(row.message)), id: 'execution' }), Number(row.id));
      store.db.prepare('INSERT INTO batch_traces VALUES(?,?)').run(batch.id, Number(row.id));
    }
    store.db.prepare("INSERT INTO batch_deliveries(batchId,baseUrl,connectionId,spaceId,kind,status,attempts,error) VALUES(?,?,?,?,?,'failed',1,?)")
      .run(batch.id, 'http://fixture', batch.connectionId, 'space', 'live', error);
    return { store, path, batch, messages };
  }

  test('409 repair previews without writes; applying backs up and preserves evidence without queueing an upload', t => {
    const { store, path, batch, messages } = fixture(t);
    const raw = store.rows('SELECT id,sourceId,raw FROM traces');
    const readonly = new DatabaseSync(path, { readOnly: true });
    const preview = repairRejectedMessageIds(readonly); readonly.close();
    assert.equal(preview.repairs.length, 1); assert.equal(preview.backup, null);
    assert.deepEqual(store.batches()[0]!.messages, messages);
    const repaired = repairRejectedMessageIds(store.db, { apply: true });
    assert.equal(repaired.applied, true); assert.ok(repaired.backup && existsSync(repaired.backup));
    assert.equal(statSync(repaired.backup).mode & 0o777, 0o600);
    const backup = new DatabaseSync(repaired.backup, { readOnly: true });
    assert.equal(backup.prepare('SELECT messages FROM batches WHERE id=?').get(batch.id)!.messages, JSON.stringify(messages)); backup.close();
    const current = store.batches()[0]!;
    assert.equal(current.status, 'blocked'); assert.equal(current.attempts, 1); assert.equal(current.taskId, null);
    assert.equal(new Set(current.messages.map(message => message.id)).size, current.messages.length);
    const bodies = (rows: typeof messages) => rows.map(({ id: _id, ...body }) => body);
    assert.deepEqual(bodies(current.messages as typeof messages), bodies(messages));
    assert.deepEqual(store.rows('SELECT id,sourceId,raw FROM traces'), raw);
    const replay = filterUploadTraces(store.rows('SELECT * FROM traces').map(row => ({ ...row, message: JSON.parse(String(row.message)) }))).map(row => row.message);
    assert.deepEqual(replay, current.messages);
    assert.equal(store.row('SELECT status FROM batch_deliveries')!.status, 'blocked');
    assert.equal(store.row('SELECT count(*) n FROM diagnostics')!.n, 1);
    assert.equal(repairRejectedMessageIds(store.db, { apply: true }).repairs.length, 0);
  });

  test('repair rolls back canonical rows and snapshots together when a write fails', t => {
    const { store } = fixture(t);
    const before = store.rows('SELECT * FROM traces'), batches = store.rows('SELECT * FROM batches');
    store.db.exec("CREATE TRIGGER fail_repair BEFORE UPDATE ON batches WHEN NEW.status='blocked' BEGIN SELECT RAISE(ABORT,'fixture failure'); END");
    assert.throws(() => repairRejectedMessageIds(store.db, { apply: true }), /fixture failure/);
    assert.deepEqual(store.rows('SELECT * FROM traces'), before);
    assert.deepEqual(store.rows('SELECT * FROM batches'), batches);
    assert.equal(store.row('SELECT count(*) n FROM diagnostics')!.n, 0);
  });
}
