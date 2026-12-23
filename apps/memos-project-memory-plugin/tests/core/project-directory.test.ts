import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, mkdirSync, rmSync, symlinkSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { profiles } from '../../src/adapters/registry.ts';
import { PluginService, seedLegacyBatch } from '../helpers/configured-service.ts';
import { HistoryService } from '../../src/server/history.ts';
import { addMemory } from '../../src/server/add.ts';
import { contextScope } from '../../src/server/personal.ts';

function fixture(t: TestContext) {
    const home = mkdtempSync(join(tmpdir(), 'pm-exact-project-'));
    const service = new PluginService(join(home, 'data'), { home, codexRoots: [] });
    t.after(async () => { await service.stop(); rmSync(home, { recursive: true, force: true }); });
    service.configure({ apiKey: 'fixture-key' });
    const bind = (root: string, agent: string, space: string) => service.store.bindProject(root, root, space, service.config.value.baseUrl, agent);
    return { home, service, bind };
}

test('every Agent matches only the registered project directory and binding a parent leaves child sessions independent', async t => {
    const { service, bind } = fixture(t);
    for (const { agentId } of profiles) await t.test(agentId, () => {
        const root = '/projects/' + agentId, cwd = root + '/child';
        const session = service.store.registerSession({ agentType: agentId, nativeSessionId: agentId, cwd });
        const parent = bind(root, agentId, 'parent');
        assert.equal(service.store.projectForDirectory(root)?.id, parent.id);
        assert.equal(service.store.projectForDirectory(cwd), undefined);
        assert.equal(service.store.memory.resolve(agentId, cwd), undefined);
        assert.equal(service.store.session(session.id)?.objectId, session.objectId);
        const child = bind(cwd, agentId, 'child');
        assert.equal(service.store.projectForDirectory(cwd + '/.')?.id, child.id);
        assert.equal(service.store.memory.resolve(agentId, cwd)?.id, child.scopeId);
        assert.equal(service.store.session(session.id)?.objectId, child.scopeId);
        assert.equal(service.store.memory.resolve(agentId, cwd + '/nested'), undefined);
        assert.equal(service.store.memory.resolve(agentId, root + '-other'), undefined);
    });
});

test('WorkBuddy does not resolve a nested directory through a real-path parent fallback', t => {
    const { home, service, bind } = fixture(t);
    const root = join(home, 'project'), alias = join(home, 'alias');
    mkdirSync(join(root, 'child'), { recursive: true });
    symlinkSync(root, alias, 'dir');
    bind(root, 'workbuddy', 'parent');
    assert.equal(service.store.memory.resolve('workbuddy', join(alias, 'child')), undefined);
});

test('project discovery and Space dialogs keep a child directory separate from a registered parent', async t => {
    const { service, bind } = fixture(t);
    const root = '/work', cwd = root + '/child', agentType = 'deepseek-harness';
    const parent = bind(root, agentType, 'parent');
    service.store.registerSession({ agentType, nativeSessionId: 'child', cwd });
    t.mock.method(service['automaticSpace'], 'ensure', async () => {});
    const { createContext } = await service.createContext({ agentType, nativeSessionId: 'child', cwd, event: 'turn-start', turnKey: 'one' });
    const result = await service.projectSpacesDialog({ context: createContext });
    assert.equal(result.data?.root, cwd);
    assert.deepEqual(result.data?.spaces, []);
    const projects = await service.projects(agentType);
    assert.ok(projects.some(project => project.root === cwd && project.id && project.id !== parent.id));
    assert.ok(projects.some(project => project.root === root && project.id === parent.id));
});

for (const alreadyBound of [false, true]) test(`resuming a legacy child session ${alreadyBound ? 'reuses' : 'initializes'} its exact project and preserves accepted parent batches`, async t => {
    const { service, bind } = fixture(t);
    const agentType = 'deepseek-harness', cwd = '/work/child';
    const parent = bind('/work', agentType, 'parent');
    if (alreadyBound) bind(cwd, agentType, 'child-space');
    const session = service.store.registerSession({ agentType, nativeSessionId: 'legacy', cwd });
    service.store.db.prepare('UPDATE sessions SET objectId=? WHERE id=?').run(parent.scopeId, session.id);
    service.store.db.prepare('UPDATE tasks SET projectId=?,objectId=? WHERE id=?').run(parent.id, parent.scopeId, session.taskId);
    service.store.db.prepare("INSERT INTO batches(id,sessionId,objectId,spaceIds,messages,status,uploaded,attempts,taskId,createdAt) VALUES(?,?,?,'[\"parent\"]','[]','accepted',1,1,'accepted-parent-task',?)")
        .run('accepted-parent', session.id, parent.scopeId, new Date().toISOString());
    const before = service.store.row('SELECT * FROM batches WHERE id=?', 'accepted-parent');
    assert.equal(service.store.memory.forSession(service.store.session(session.id)!), undefined);
    const calls: string[] = [];
    service.cloud.call = async (endpoint, input: any) => {
        calls.push(endpoint);
        assert.equal(endpoint, 'create/space');
        assert.deepEqual(input, { space_name: 'child' });
        return { space_id: 'child-space' } as any;
    };
    const { createContext } = await service.createContext({ agentType, nativeSessionId: 'legacy', cwd, event: 'turn-start', turnKey: 'next' });
    const child = service.store.memory.resolve(agentType, cwd);
    assert.ok(child);
    assert.equal(child.root, cwd);
    assert.deepEqual(child.spaceIds, ['child-space']);
    assert.equal(service.store.session(session.id)?.objectId, child.id);
    const result = await service.projectSpacesDialog({ context: createContext });
    assert.equal(result.data?.root, cwd);
    assert.deepEqual(result.data?.spaces, [{ spaceId: 'child-space', name: alreadyBound ? '' : 'child' }]);
    assert.deepEqual(service.store.row('SELECT * FROM batches WHERE id=?', 'accepted-parent'), before);
    assert.deepEqual(calls, alreadyBound ? [] : ['create/space']);
});

test('a legacy queued upload cannot send a child session to its old parent project', t => {
    const { service, bind } = fixture(t);
    const agentType = 'qwen-code';
    bind('/work', agentType, 'parent');
    const session = service.store.registerSession({ agentType, nativeSessionId: 'legacy', cwd: '/work' });
    service.store.startTurn(session.id, 'old');
    const time = new Date(Date.now() + 1000).toISOString();
    assert.equal(service.store.capture(session.id, [{ sourceId: 'user', raw: { role: 'user', content: 'child-only fact', timestamp: time }, message: { role: 'user', content: 'child-only fact' } }]), 1);
    seedLegacyBatch(service.store, session.id, 'old');
    service.deliveries.queueLive();
    const pending = service.deliveries.nextPending();
    assert.ok(pending);
    service.store.db.prepare('UPDATE sessions SET cwd=? WHERE id=?').run('/work/child', session.id);
    assert.equal(service.deliveries.ready(pending), undefined);
    assert.equal(service.deliveries.nextPending(), undefined);
});

test('legacy parent associations cannot admit child reads, writes or local history before rebinding', async t => {
    const { service, bind, home } = fixture(t);
    const agentType = 'deepseek-harness', cwd = '/work/child';
    const parent = bind('/work', agentType, 'parent');
    const session = service.store.registerSession({ agentType, nativeSessionId: 'legacy', cwd });
    service.store.db.prepare('UPDATE sessions SET objectId=? WHERE id=?').run(parent.scopeId, session.id);
    service.store.db.prepare('UPDATE tasks SET projectId=?,objectId=? WHERE id=?').run(parent.id, parent.scopeId, session.taskId);
    const turn = service.store.startTurn(session.id, 'old');
    const time = new Date().toISOString();
    service.store.db.prepare('INSERT INTO traces(sessionId,conversationId,sourceId,raw,message,createdAt) VALUES(?,?,?,?,?,?)')
        .run(session.id, turn.id, 'legacy-message', '{}', JSON.stringify({ role: 'user', content: 'child-only fact', chat_time: time }), time);
    service.store.db.prepare('UPDATE turns SET completedAt=? WHERE id=?').run(time, turn.id);
    t.mock.method(service['automaticSpace'], 'ensure', async () => {});
    service.cloud.call = async () => { throw new Error('parent memory must not be contacted'); };
    const { createContext } = await service.createContext({ agentType, nativeSessionId: 'legacy', cwd, event: 'turn-start', turnKey: 'next' });
    const identity = await service.projectContext(createContext);
    assert.ok(identity);
    assert.equal(contextScope(service, identity), undefined);
    assert.equal((await addMemory(service, { context: createContext, spaceId: 'parent', text: 'must stay local' })).status, 'NOT_BOUND');
    const history = new HistoryService(service.store, { home, codexRoots: [] });
    t.after(() => history.close());
    const selection = await history.selectTurns(parent.scopeId, '2000-01-01T00:00:00.000Z', new Date(Date.now() + 1000).toISOString(), 10);
    assert.deepEqual(selection.turns, []);
    assert.ok(service.store.row('SELECT id FROM turns WHERE id=?', turn.id));
});

test('an explicit subagent retains its parent project without initializing a Space for its execution directory', async t => {
    const { service, bind } = fixture(t);
    const agentType = 'deepseek-harness', cwd = '/work';
    const parent = bind(cwd, agentType, 'parent');
    service.store.registerSession({ agentType, nativeSessionId: 'parent', cwd });
    await service.createContext({ agentType, nativeSessionId: 'parent', cwd, event: 'turn-start', turnKey: 'parent-turn' });
    service.cloud.call = async () => { throw new Error('a subagent must not create a separate project'); };
    const source = { agentType, nativeSessionId: 'child', parentNativeSessionId: 'parent', cwd: '/temporary-worktree' };
    const session = service.store.registerSession(source);
    assert.equal(service.store.memory.forSession(session)?.id, parent.scopeId);
    const { createContext } = await service.createContext({ ...source, event: 'turn-start', turnKey: 'child-turn' });
    const result = await service.projectSpacesDialog({ context: createContext });
    assert.equal(result.data?.root, cwd);
    assert.deepEqual(result.data?.spaces, [{ spaceId: 'parent', name: '' }]);
    assert.equal(service.store.projectForDirectory(source.cwd), undefined);
    assert.equal(service.store.rows('SELECT * FROM bindings').length, 1);
});
