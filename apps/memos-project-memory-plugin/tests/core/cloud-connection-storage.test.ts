import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync, readdirSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { Configuration } from '../../src/config/config.ts';
import { Store } from '../helpers/configured-service.ts';
import { Deliveries } from '../../src/storage/deliveries.ts';
import { DatabaseSync } from 'node:sqlite';

test('legacy connection migration backs up data, assigns engineering identity and preserves accepted snapshots', t => {
    const dir = mkdtempSync(join(tmpdir(), 'pm-legacy-cloud-'));
    const config = new Configuration(dir), path = join(dir, 'memory.sqlite');
    config.update({ baseUrl: 'http://localhost:9999/product', apiKey: 'fixture-key' });
    let store = new Store(path, config);
    const project = store.bindProject('demo', '/demo', 'A', config.value.baseUrl, 'codex-cli');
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

test('three-part connection identities are backed up and retained without adopting current credentials', t => {
    const dir = mkdtempSync(join(tmpdir(), 'pm-credential-legacy-'));
    const config = new Configuration(dir), path = join(dir, 'memory.sqlite');
    config.update({ apiKey: 'fixture-current-account' });
    let store = new Store(path, config);
    const project = store.bindProject('demo', '/demo', 'A', config.value.baseUrl, 'copilot-cli');
    const legacy = JSON.stringify(['engineering', config.value.baseUrl, '']);
    store.db.prepare('UPDATE bindings SET connectionId=? WHERE objectId=?').run(legacy, project.scopeId);
    store.close();
    store = new Store(path, config);
    t.after(() => { store.close(); rmSync(dir, { recursive: true, force: true }); });
    assert.equal(store.binding(project.scopeId)!.connectionId, legacy);
    assert.equal(store.memory.resolve('copilot-cli', '/demo'), undefined);
    assert.ok(readdirSync(dir).some(name => name.includes('before-credential-connections')));
    const files = readdirSync(dir).filter(name => name.includes('before-credential-connections'));
    store.close();
    store = new Store(path, config);
    assert.deepEqual(readdirSync(dir).filter(name => name.includes('before-credential-connections')), files);
});


test('snapshots with unknown legacy connection identity remain unavailable after restart', t => {
    const dir = mkdtempSync(join(tmpdir(), 'pm-unknown-connection-'));
    const config = new Configuration(dir), path = join(dir, 'memory.sqlite');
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


test('retiring saved algorithm settings does not acquire their bindings as engineering bindings', t => {
    const directory = mkdtempSync(join(tmpdir(), 'pm-retired-protocol-'));
    let config = new Configuration(directory);
    config.update({ baseUrl: 'http://localhost/openmem/v1', apiKey: 'fixture-key' });
    const path = join(directory, 'memory.sqlite');
    let store = new Store(path, config);
    const project = store.bindProject('Project', '/fixture/project', 'space', config.value.baseUrl, 'qwen-code');
    const parts = JSON.parse(store.connectionId());
    parts[0] = 'algorithm'; parts[2] = 'old-project';
    const previous = JSON.stringify(parts);
    store.db.prepare('UPDATE bindings SET connectionId=? WHERE objectId=?').run(previous, project.scopeId);
    store.close();
    writeFileSync(config.path, JSON.stringify({ ...config.value, apiMode: 'algorithm', cloudProjectId: 'old-project' }));
    config = new Configuration(directory);
    store = new Store(path, config);
    t.after(() => { store.close(); rmSync(directory, { recursive: true, force: true }); });
    assert.equal(store.binding(project.scopeId)!.connectionId, previous);
    assert.equal(store.memory.resolve('qwen-code', '/fixture/project'), undefined);
    assert.notEqual(store.connectionId(), previous);
});
