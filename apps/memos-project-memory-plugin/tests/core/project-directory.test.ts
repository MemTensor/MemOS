import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, mkdirSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { profiles } from '../../src/adapters/registry.ts';
import { PluginService, seedLegacyBatch, configureAgent } from '../helpers/configured-service.ts';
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
    for (const { agentId } of profiles.filter(profile => !['codex-cli','antigravity-app'].includes(profile.agentId))) await t.test(agentId, () => {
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

test('Grok Build uses the local sidebar, retaining workspace names and excluding removed or remote entries', async t => {
    const { home, service } = fixture(t);
    configureAgent(home, 'grok-build');
    service.store.registerSession({ agentType: 'grok-build', nativeSessionId: 'stale', cwd: '/historical' });
    const config = join(home, 'design.code-workspace');
    writeFileSync(config, JSON.stringify({folders:[{path:'/design'},{path:'/research'}]}));
    const directory = join(home, 'Library/Application Support/Cursor/User/globalStorage');
    mkdirSync(directory, { recursive: true });
    const db = new DatabaseSync(join(directory, 'state.vscdb'));
    const uri = (fsPath: string) => ({ scheme: 'file', fsPath });
    try {
        db.exec('CREATE TABLE ItemTable(key TEXT PRIMARY KEY, value TEXT)');
        const save = db.prepare('INSERT INTO ItemTable VALUES(?,?)');
        save.run('cursor/glass.additionalProjects', JSON.stringify([
            { id:'team', type:'workspace', name:'Team workspace', workspaceIdentifier:{configPath:uri(config)} },
            { id:'doc', type:'workspace', name:'Documents', workspaceIdentifier:{uri:uri('/doc')} },
            { id:'doc2', type:'workspace', name:'Document review', workspaceIdentifier:{uri:uri('/doc')} },
            { id:'gone', type:'workspace', name:'Removed', workspaceIdentifier:{uri:uri('/gone')} },
            { id:'cloud', type:'repo', name:'Remote repository' },
        ]));
        save.run('cursor/glass.removedProjects', JSON.stringify([{id:'gone'}]));
    } finally { db.close(); }
    assert.deepEqual(await service.projects('grok-build'), [
        { name:'Team workspace', root:config, workspaceKey:'team', workspaceFile:true },
        { name:'Documents', root:'/doc', workspaceKey:'doc', bindingUnavailable:'shared-directory' },
        { name:'Document review', root:'/doc', workspaceKey:'doc2', bindingUnavailable:'shared-directory' },
    ]);
    await assert.rejects(service.bindProject({ agentType:'grok-build', root:config, spaceName:'fixture' }), /single-folder workspace/);
    await assert.rejects(service.bindProject({ agentType:'grok-build', workspaceKey:'doc2', root:'/doc', spaceName:'fixture' }), /verified working directory/);
});

test('WorkBuddy follows active named workspaces instead of offering one-off task directories', async t => {
    const { home, service } = fixture(t);
    configureAgent(home, 'workbuddy');
    service.store.registerSession({ agentType:'workbuddy', nativeSessionId:'temporary', cwd:join(home, 'WorkBuddy/2026-12-24-12-01-02') });
    const directory = join(home, '.workbuddy');
    mkdirSync(directory);
    const db = new DatabaseSync(join(directory, 'workbuddy.db'));
    try {
        db.exec(`CREATE TABLE spaces(name TEXT,primary_folder_path TEXT,create_folder_path TEXT,status TEXT,deleted_at INTEGER,transport TEXT);
            INSERT INTO spaces VALUES('Team workspace','/work',NULL,'active',-1,'local'),('Deleted','/old',NULL,'active',1,'local');`);
    } finally { db.close(); }
    assert.deepEqual(await service.projects('workbuddy'), [{name:'Team workspace',root:'/work'}]);
});

test('Qianwen Office discovers the working folder in native session metadata before capture', async t => {
    const { home, service } = fixture(t);
    configureAgent(home, 'qwenwork-cn');
    const directory = join(home, '.qwenworkcn/projects/native-folder');
    mkdirSync(directory, { recursive:true });
    writeFileSync(join(directory, 'session.jsonl'), JSON.stringify({type:'workspace-directories', directories:['/work']}) + '\n'
        + JSON.stringify({type:'user', cwd:'/work', sessionId:'session'}) + '\n');
    assert.deepEqual(await service.projects('qwenwork-cn'), [{ name:'work', root:'/work' }]);
});

test('OpenCode offers native projects and retains working folders for global sessions', async t => {
    const { home, service } = fixture(t);
    configureAgent(home, 'opencode-v2');
    const directory = join(home, '.local/share/opencode');
    mkdirSync(directory, { recursive:true });
    const db = new DatabaseSync(join(directory, 'opencode.db'));
    try {
        db.exec(`CREATE TABLE project(id TEXT,name TEXT,worktree TEXT,time_updated INTEGER);
          CREATE TABLE session_v2(project_id TEXT,directory TEXT,parent_id TEXT,id TEXT,version TEXT);
          CREATE TABLE session_message(id,session_id,type,seq,time_created,data);
          INSERT INTO project VALUES('global',NULL,'/',3),('repo','Team repo','/repo',2),('solo','Solo','/solo',1);
          INSERT INTO session_v2 VALUES('repo','/repo',NULL,'a','2.3.2'),('repo','/worktree',NULL,'b','2.3.2'),('global','/notes',NULL,'c','2.3.2'),('global','/subagent-temp','parent','d','2.3.2');`);
    } finally { db.close(); }
    assert.deepEqual(await service.projects('opencode-v2'), [
        { name:'Team repo', root:'/repo', workspaceKey:'repo', bindingUnavailable:'multiple-directories' },
        { name:'Solo', root:'/solo', workspaceKey:'solo' },
        { name:'notes', root:'/notes' },
    ]);
});
test('Codex project choices follow the desktop sidebar even when projects share a directory', async t => {
    const { home, service } = fixture(t);
    configureAgent(home, 'codex-cli');
    const legacy = service.store.bindProject('Legacy directory', '/work', 'legacy-space', service.config.value.baseUrl, 'claude-code');
    service.store.db.prepare("UPDATE project_agents SET agentType='codex-cli' WHERE id=?").run(legacy.scopeId);
    service.store.registerSession({ agentType: 'codex-cli', nativeSessionId: 'old-session', cwd: '/old' });
    const codexHome = join(home, '.codex');
    mkdirSync(codexHome, { recursive: true });
    const db = new DatabaseSync(join(codexHome, '.codex-global-state.sqlite'));
    t.after(() => db.close());
    const initialRevision = service.projectNames.revision;
    assert.deepEqual(await service.projects('codex-cli'), []);
    assert.equal(service.projectNames.revision, initialRevision);
    db.exec('CREATE TABLE settings(scope TEXT, key TEXT, value TEXT, PRIMARY KEY(scope,key))');
    const put = db.prepare("INSERT OR REPLACE INTO settings VALUES('global',?,?)");
    put.run('local-projects', JSON.stringify({
        a: { id: 'a', name: 'Research', rootPaths: ['/work'] },
        b: { id: 'b', name: 'Design', rootPaths: ['/work'] },
        c: { id: 'c', name: 'New Project', rootPaths: ['/new'] },
    }));
    put.run('project-order', JSON.stringify(['b', 'c', 'a']));
    const expected = [
        { hostProjectId: 'b', name: 'Design', root: '/work' },
        { hostProjectId: 'c', name: 'New Project', root: '/new' },
        { hostProjectId: 'a', name: 'Research', root: '/work' },
    ];
    assert.deepEqual(await service.projects('codex-cli'), expected);
    const revision = service.projectNames.revision;
    db.exec('ALTER TABLE settings RENAME TO unavailable');
    await service.projectNames.refresh();
    assert.deepEqual(await service.projects('codex-cli'), expected);
    assert.deepEqual(await service.projects('codex-cli', true), expected);
    assert.equal(service.projectNames.revision, revision);
    assert.equal(service.store.codexProjects.available(), false);
    assert.equal(service.store.codexProjects.project('a'), undefined);
    db.exec('ALTER TABLE unavailable RENAME TO settings');
    for (const invalid of ['{', 'null', '{"a":{}}']) {
        put.run('local-projects', invalid);
        assert.deepEqual(await service.projects('codex-cli', true), expected);
    }
    put.run('local-projects', '{}');
    assert.deepEqual(await service.projects('codex-cli', true), []);
    assert.equal(service.projectNames.revision, revision + 1);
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
