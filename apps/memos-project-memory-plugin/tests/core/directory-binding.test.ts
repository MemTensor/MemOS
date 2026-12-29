import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync, mkdirSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { PluginService, accountSpaces, codexProject, configureAgent } from '../helpers/configured-service.ts';

function fixture(t: TestContext) {
    const home = mkdtempSync(join(tmpdir(), 'directory-space-'));
    const root = join(home, 'work');
    mkdirSync(root);
    const roots = join(home, '.codex/sessions');
    mkdirSync(roots, {recursive:true});
    const service = new PluginService(join(home, 'data'), { home, codexRoots: [roots] });
    t.after(async () => { await service.stop(); rmSync(home, { recursive: true, force: true }); });
    service.configure({ apiKey: 'fixture' });
    accountSpaces(service, 'A', 'B', 'C');
    for (const agent of ['qwen-code', 'claude-code', 'codex-cli']) configureAgent(home, agent);
    const native = codexProject(service.store, root, ['chat']);
    writeFileSync(join(roots,'rollout-chat.jsonl'), JSON.stringify({ type:'session_meta', timestamp:new Date().toISOString(), payload:{ id:'chat', cwd:root, source:'cli' } })+'\n');
    const bind = (agentType: string, spaceId: string, path = root) =>
        service.bindProject({ agentType, root: path, spaceId, ...(agentType === 'codex-cli' ? { hostProjectId: native.id } : {}) });
    const ids = (scope: string) => service.store.binding(scope)?.spaceIds;
    return { home, root, service, bind, ids };
}

test('one directory shares bindings, replacement and removal without sharing session identities', async t => {
    const { service, root, bind, ids } = fixture(t);
    const first = await bind('qwen-code', 'A');
    const second = await bind('claude-code', 'B');
    assert.notEqual(first.scopeId, second.scopeId);
    for (const id of [first.scopeId, second.scopeId]) assert.deepEqual(ids(id), ['A','B']);
    const parent = await bind('qwen-code', 'A', join(root, '..'));
    const child = await bind('qwen-code', 'A', join(root, 'nested'));
    service.replaceSpace(second.scopeId, 'A', 'C', 'New');
    for (const id of [first.scopeId, second.scopeId]) assert.deepEqual(ids(id), ['B','C']);
    service.unbind(first.scopeId, 'B');
    assert.deepEqual(ids(second.scopeId), ['C']);
    assert.deepEqual(ids(parent.scopeId), ['A']);
    assert.deepEqual(ids(child.scopeId), ['A']);
});

test('another Agent reuses the Space on its first turn without creating or backfilling again', async t => {
    const { service, root, bind, ids } = fixture(t);
    const first = await bind('qwen-code', 'A');
    const cloud = t.mock.method(service.cloud, 'call', async () => { throw new Error('Unexpected cloud creation'); });
    const identity = { agentType: 'claude-code', nativeSessionId: 'chat', nativeTurnId: 'start', cwd: root, event: 'turn-start' };
    await service.createContext(identity);
    const other = service.store.memory.resolve('claude-code', root, true, 'chat');
    assert.deepEqual(other?.spaceIds, ['A']);
    assert.equal(cloud.mock.callCount(), 0);
    assert.ok(service.store.row('SELECT 1 FROM creation_upload_grants WHERE scopeId=? AND spaceId=? AND nativeSessionId=? AND nativeTurnId=?',
        other!.id, 'A', 'chat', 'start'));
    assert.equal(service.store.rows('SELECT * FROM auto_history_jobs').length, 1);
    assert.notEqual(first.scopeId, other?.id);
    const context = (await service.createContext({ agentType: 'claude-code', nativeSessionId: 'claude', nativeTurnId: 'turn', event: 'turn-start', cwd: root })).createContext;
    assert.deepEqual((await service.projectSpacesDialog({context})).data?.spaces.map(item => item.spaceId), ['A']);
    assert.equal((await service.unbindDialog({context, spaceId: 'A'})).status, 'UNBOUND');
    assert.deepEqual(ids(first.scopeId), []);
    assert.deepEqual(ids(other!.id), []);
});

test('switch rolls back all Agent bindings together on a failed write', async t => {
    const { service, bind, ids } = fixture(t);
    const a = await bind('qwen-code', 'A'), b = await bind('claude-code', 'A');
    const write = service.store.bind.bind(service.store);
    t.mock.method(service.store, 'bind', (...args: Parameters<typeof write>) => {
        if (args[0] === b.scopeId) throw new Error('write rejected');
        return write(...args);
    });
    assert.throws(() => service.replaceSpace(a.scopeId, 'A', 'B', 'New'), /write rejected/);
    assert.deepEqual(ids(a.scopeId), ['A']);
    assert.deepEqual(ids(b.scopeId), ['A']);
});

test('a symbolic link joins its physical directory, but different roots and cloud connections remain independent', async t => {
    const { service, root, home, bind, ids } = fixture(t);
    const alias = join(home, 'alias');
    symlinkSync(root, alias, 'dir');
    const original = await bind('qwen-code', 'A');
    const linked = await bind('claude-code', 'B', alias);
    const unrelated = await bind('qwen-code', 'C', join(home, 'unrelated', 'work'));
    assert.deepEqual(ids(linked.scopeId), ['A','B']);
    assert.deepEqual(ids(original.scopeId), ['A','B']);
    assert.deepEqual(ids(unrelated.scopeId), ['C']);
    assert.equal(service.store.rows('SELECT * FROM auto_history_jobs WHERE scopeId=? AND spaceId=?', linked.scopeId, 'A').length, 0);
    service.configure({ apiKey: 'another-fixture' });
    accountSpaces(service, 'C');
    const other = await bind('claude-code', 'C');
    assert.deepEqual(ids(other.scopeId), ['C']);
    assert.deepEqual(ids(linked.scopeId), ['A','B']);
    service.unbind(other.scopeId, 'C');
    assert.deepEqual(ids(original.scopeId), ['A','B']);
});

test('concurrent directory and native project starts create one Space per binding scope', async t => {
    const { service, root } = fixture(t);
    let calls = 0;
    service.cloud.call = async <T>(path: string) => {
        if (path === 'get/memory') return { topic_detail_list: [] } as T;
        assert.equal(path, 'create/space');
        const id = String(++calls);
        await new Promise(resolve => setTimeout(resolve, 60));
        return { space_id: id, space_name: 'Shared' } as T;
    };
    await Promise.all(['codex-cli','claude-code','qwen-code'].map(agentType =>
        service.createContext({ agentType, nativeSessionId: agentType === 'codex-cli' ? 'chat' : agentType,
            nativeTurnId: 'one', cwd: root, event: 'turn-start' })));
    assert.equal(calls, 2);
    const scopes = service.store.memory.all().filter(scope => scope.root === root);
    assert.equal(scopes.length, 3);
    for (const scope of scopes) assert.equal(scope.spaceIds.length, 1);
    assert.equal(new Set(scopes.map(scope => scope.spaceIds[0])).size, 2);
    const shared = scopes.filter(s => s.agentType !== 'codex-cli');
    assert.deepEqual(shared[0]!.spaceIds, shared[1]!.spaceIds);
    assert.equal(service.store.rows('SELECT * FROM auto_history_jobs').length, 2);
});

test('divergent legacy targets never silently fan out uploads to a newly arriving Agent', async t => {
    const { service, root, ids, bind } = fixture(t);
    const legacy = (agent: string, target: string) => service.store.bindProject('Work', root, target, service.config.value.baseUrl, agent);
    const a = legacy('qwen-code', 'A'), b = legacy('claude-code', 'B');
    const other = service.store.memory.ensure(a.id, 'grok-build');
    assert.equal(service.store.directoryBindings.inherit(other), 'conflict');
    const app = await bind('codex-cli', 'C');
    assert.deepEqual(ids(app.scopeId), ['C']);
    assert.deepEqual(ids(a.scopeId), ['A']);
    assert.deepEqual(ids(b.scopeId), ['B']);
    assert.ok(!ids(other)?.length);
});

test('ChatGPT sidebar projects bind, switch and unbind independently on the same root', async t => {
    const { service, root, bind, ids } = fixture(t);
    const first = await bind('codex-cli', 'A');
    const second = codexProject(service.store, root, ['second-chat'], 'Second', 'second');
    const local = await service.bindProject({ agentType: 'codex-cli', root, hostProjectId: second.id, spaceId: 'B' });
    assert.deepEqual(ids(first.scopeId), ['A']);
    assert.deepEqual(ids(local.scopeId), ['B']);
    const third = await bind('claude-code', 'C');
    service.replaceSpace(local.scopeId, 'B', 'C', 'New');
    assert.deepEqual(ids(local.scopeId), ['C']);
    service.unbind(local.scopeId, 'C');
    assert.deepEqual(ids(local.scopeId), []);
    assert.deepEqual(ids(first.scopeId), ['A']);
    assert.deepEqual(ids(third.scopeId), ['C']);
});

test('CLI binding from another adapter and Viewer unbinding operate on the same directory', async t => {
    const { service, root, bind, ids } = fixture(t);
    const peer = await bind('qwen-code', 'A');
    const { createContext: context } = await service.createContext({
        agentType: 'claude-code', nativeSessionId: 'peer', nativeTurnId: 'one', cwd: root, event: 'turn-start',
    });
    const result = await service.bindDialog({ context, spaceId: 'B' });
    assert.ok(result.ok, JSON.stringify(result.error));
    assert.deepEqual(ids(peer.scopeId), ['A', 'B']);
    assert.deepEqual(service.projectSpaces(result.data!.scopeId).map(space => space.spaceId), ['A', 'B']);
    service.unbind(peer.scopeId, 'A');
    assert.deepEqual((await service.projectSpacesDialog({ context })).data?.spaces.map(item => item.spaceId), ['B']);
    assert.deepEqual(ids(result.data!.scopeId), ['B']);
    service.unbind(result.data!.scopeId, 'B');
    assert.deepEqual(ids(peer.scopeId), []);
    assert.equal((await service.projectSpacesDialog({ context })).status, 'EMPTY');
});

test('an existing directory setting survives a restart and a new host does not change the old upload boundary', async t => {
    const { service, root, home, bind } = fixture(t);
    const scope = await bind('qwen-code', 'A');
    const cutoff = () => service.store.row('SELECT boundAt FROM bindings WHERE objectId=?', scope.scopeId)!.boundAt;
    const before = cutoff();
    const token = (await service.createContext({ agentType: 'qwen-code', nativeSessionId: 'q', nativeTurnId: 'one', cwd: root, event: 'turn-start' })).createContext;
    assert.equal((await service.projectSpacesDialog({context:token})).status, 'FOUND');
    assert.equal(cutoff(), before);
    await service.stop();
    const next = new PluginService(join(home,'data'), { home, codexRoots: [] });
    try {
        const identity = { agentType: 'claude-code', nativeSessionId:'fresh', nativeTurnId:'one', cwd:root, event:'turn-start' };
        await next.createContext(identity);
        assert.deepEqual(next.store.memory.resolve(identity.agentType,root)?.spaceIds, ['A']);
        assert.equal(next.store.row('SELECT boundAt FROM bindings WHERE objectId=?',scope.scopeId)?.boundAt, before);
        assert.equal(next.store.rows('SELECT * FROM auto_history_jobs').length, 1);
    } finally { await next.stop(); }
});
