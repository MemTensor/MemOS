import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, mkdir, writeFile, appendFile, rm } from 'node:fs/promises';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { PluginService } from '../../src/server/service.ts';
import { installAdapter } from '../../src/adapters/installer.ts';

async function fixture(t: TestContext) {
    const home = await mkdtemp(join(tmpdir(), 'pm-disconnect-'));
    const roots = join(home, 'sessions'), root = join(home, 'project'), data = join(home, 'data');
    await mkdir(roots); await mkdir(root);
    await installAdapter('codex-cli', { home });
    let service = new PluginService(data, { home, codexRoots: [roots] });
    const uploads: unknown[] = [];
    const configure = () => {
        service.configure({ baseUrl: 'http://fixture.invalid', authMode: 'none' });
        service.cloud.call = async (endpoint, body) => {
            if (endpoint === 'add/message') { uploads.push(body); return { success: true, task_id: 'fixture-task' } as any; }
            return { topic_detail_list: [] } as any;
        };
    };
    configure();
    const { scopeId } = service.store.bindProject('Project', root, 'space', service.config.value.baseUrl, 'codex-cli');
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
        async reopen() { await service.stop(); service = new PluginService(data, { home, codexRoots: [roots] }); configure(); },
    };
}

test('removing Agent configuration stops native collection and queued uploads while retaining the Space binding after restart', async t => {
    const f = await fixture(t);
    await f.appendTurn('before');
    await f.service.captureCodex(true);
    assert.equal(f.service.store.rows('SELECT id FROM traces').length, 2);
    assert.equal(f.service.store.batches().length, 1);
    await f.appendTurn('before-history');
    await f.service.captureCodex(true);
    const records = f.service.store.rows('SELECT sourceId FROM traces ORDER BY id DESC LIMIT 2').map(row => ({ nativeSessionId: 'native', sourceId: String(row.sourceId) }));
    f.service.deliveries.queueHistory(f.scopeId, ['space'], records);
    f.service.deliveries.queueLive();
    assert.deepEqual(f.service.store.rows("SELECT DISTINCT kind FROM batch_deliveries WHERE status='pending' ORDER BY kind").map(row => row.kind), ['history', 'live']);
    await rm(join(f.home, '.memos-project-memory/adapters/codex-cli.json'));
    await f.appendTurn('disconnected');
    await f.service.captureCodex(true);
    assert.equal(f.service.store.rows('SELECT id FROM traces').length, 4, 'disconnected Agent must not import additional transcript messages');
    assert.equal(f.service.bindingState().find(scope => scope.id === f.scopeId)?.active, false);
    assert.equal(f.service.bindingState().find(scope => scope.id === f.scopeId)?.configured, false);
    assert.deepEqual(f.service.store.binding(f.scopeId)?.spaceIds, ['space']);
    await f.service.sync();
    assert.equal(f.uploads.length, 0, 'queued live and history uploads must not run after disconnection');
    await f.reopen();
    await f.service.sync();
    assert.equal(f.service.store.rows('SELECT id FROM traces').length, 4);
    assert.equal(f.service.bindingState().find(scope => scope.id === f.scopeId)?.active, false);
    assert.equal(f.service.bindingState().find(scope => scope.id === f.scopeId)?.configured, false);
    assert.equal(f.uploads.length, 0);
});

test('uninstall through server disables the retained project binding and closes capture admission', async t => {
    const f = await fixture(t);
    assert.equal(f.service.bindingState().find(scope => scope.id === f.scopeId)?.active, true);
    await f.service.changeAdapter('codex-cli', true);
    assert.deepEqual(f.service.store.binding(f.scopeId)?.spaceIds, ['space']);
    assert.equal(f.service.bindingState().find(scope => scope.id === f.scopeId)?.active, false);
    assert.equal(f.service.bindingState().find(scope => scope.id === f.scopeId)?.configured, false);
    await f.appendTurn('after-uninstall');
    await f.service.sync();
    assert.equal(f.service.store.rows('SELECT id FROM traces').length, 0);
    assert.equal(f.uploads.length, 0);
});

test('reinstall opens a fresh capture window and does not upload messages written while disconnected', async t => {
    const f = await fixture(t);
    const originalBinding = f.service.store.row('SELECT objectId,spaceId,baseUrl,status,boundAt,connectionId FROM bindings WHERE objectId=?', f.scopeId);
    await f.appendTurn('before');
    await f.service.captureCodex(true);
    t.mock.timers.enable({ apis: ['Date'], now: Date.now() + 1000 });
    await f.service.changeAdapter('codex-cli', true);
    assert.deepEqual(f.service.store.row('SELECT objectId,spaceId,baseUrl,status,boundAt,connectionId FROM bindings WHERE objectId=?', f.scopeId), originalBinding);
    t.mock.timers.tick(1000);
    await f.appendTurn('gap');
    await f.service.captureCodex(true);
    t.mock.timers.tick(1000);
    await installAdapter('codex-cli', { home: f.home });
    await f.service.captureCodex(true);
    const restored = f.service.bindingState().find(scope => scope.id === f.scopeId);
    assert.equal(restored?.configured, true);
    assert.equal(restored?.active, true);
    assert.deepEqual(restored?.spaceIds, ['space']);
    assert.deepEqual(f.service.store.row('SELECT objectId,spaceId,baseUrl,status,boundAt,connectionId FROM bindings WHERE objectId=?', f.scopeId), originalBinding);
    t.mock.timers.tick(1000);
    await f.appendTurn('resumed');
    await f.service.captureCodex(true);
    await f.service.sync();
    const local = JSON.stringify(f.service.store.rows('SELECT message FROM traces'));
    const uploaded = JSON.stringify(f.uploads);
    assert.doesNotMatch(local, /gap question|gap answer/);
    assert.doesNotMatch(uploaded, /gap question|gap answer/);
    assert.match(uploaded, /resumed question/);
    assert.match(uploaded, /resumed answer/);
});
