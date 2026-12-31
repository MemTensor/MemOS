import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync, mkdtempSync, renameSync, rmSync, symlinkSync } from 'node:fs';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { DatabaseSync } from 'node:sqlite';
import { profiles } from '../../src/adapters/registry.ts';
import { PluginService, Store, codexProject, configureAgent } from '../helpers/configured-service.ts';

function fixture(t: TestContext) {
    const home = mkdtempSync(join(tmpdir(), 'memos-dir-'));
    const root = join(home, 'repo'), moved = join(home, 'renamed');
    mkdirSync(root);
    const path = join(home, 'memory.sqlite');
    const store = new Store(path, undefined, home);
    t.after(() => { store.close(); rmSync(home, { recursive: true, force: true }); });
    return { home, path, store, root, moved };
}

test('directory-based adapters retain their binding across directory rename and reject a replacement', async t => {
    for (const { agentId } of profiles.filter(p => p.agentId !== 'antigravity-app')) await t.test(agentId, t => {
        const { store, root, moved } = fixture(t);
        const native = agentId === 'codex-cli' ? codexProject(store, root, ['one','two']) : undefined;
        const project = store.bindProject('project', root, 'one', 'https://example.test', agentId, '', false, native);
        const original = store.registerSession({agentType:agentId, cwd:root, nativeSessionId:'one'});
        const before = store.rows('SELECT * FROM bindings');
        renameSync(root, moved);
        const after = store.registerSession({agentType:agentId, cwd:moved, nativeSessionId:'two'});
        assert.equal(after.objectId, project.scopeId);
        assert.equal(store.memory.get(project.scopeId)?.root, moved);
        assert.equal(store.memory.forSession(original)?.id, project.scopeId);
        assert.equal(store.session(original.id)?.cwd, root);
        assert.deepEqual(store.rows('SELECT * FROM bindings'), before);
        assert.equal(store.rows('SELECT * FROM projects').length, 1);
        renameSync(moved, root);
        mkdirSync(moved);
        assert.equal(store.memory.forSession(after), undefined);
        assert.deepEqual(store.rows('SELECT * FROM bindings'), before);
    });
});

test('aliases never move the root and a read-only reader never performs a repair', t => {
    const { store, home, path, root, moved } = fixture(t);
    const alias = join(home, 'link');
    symlinkSync(root, alias, 'dir');
    const p = store.bindProject('repo',root,'space','https://example.test','claude-code');
    assert.equal(store.projectForDirectory(alias)?.id,p.id);
    assert.equal(store.memory.get(p.scopeId)?.root,root);
    renameSync(root,moved);
    const reader = new Store(new DatabaseSync(path,{readOnly:true}),undefined,home);
    try {
        assert.equal(reader.projectForDirectory(moved)?.id,p.id);
        assert.equal(store.memory.get(p.scopeId)?.root,root);
    } finally { reader.close(); }
    assert.equal(store.projectForDirectory(moved)?.id,p.id);
    assert.equal(store.memory.get(p.scopeId)?.root,moved);
});

test('agents keep their own scopes and share directory bindings across rename and unbind', t => {
    const { store, root, moved } = fixture(t);
    const a = store.bindProject('A',root,'one','https://example.test','claude-code');
    const b = store.bindProject('B',root,'two','https://example.test','cursor-cli');
    assert.equal(a.id,b.id);
    assert.notEqual(a.scopeId,b.scopeId);
    for (const scope of [a,b]) assert.deepEqual(store.binding(scope.scopeId)?.spaceIds,['one','two']);
    store.unbind(b.scopeId,'two');
    const before = store.rows('SELECT * FROM bindings');
    renameSync(root,moved);
    assert.equal(store.memory.resolve('claude-code',moved,false)?.id,a.scopeId);
    assert.equal(store.memory.resolve('cursor-cli',moved,false)?.id,b.scopeId);
    assert.deepEqual(store.rows('SELECT * FROM bindings'),before);
    for (const scope of [a,b]) assert.deepEqual(store.binding(scope.scopeId)?.spaceIds,['one']);
    store.unbind(a.scopeId,'one');
    for (const scope of [a,b]) assert.deepEqual(store.binding(scope.scopeId)?.spaceIds,[]);
});

test('all configured directory-based Agents resolve the shared directory before their first turn', t => {
    const {store,root,home} = fixture(t);
    store.bindProject('repo',root,'shared','https://example.test','claude-code');
    codexProject(store,root,['desktop']);
    const owners = new Set<string>();
    for (const {agentId} of profiles) {
        configureAgent(home,agentId);
        const scope = store.memory.resolve(agentId,root,true,'desktop');
        if (agentId === 'antigravity-app') {
            assert.equal(scope,undefined,'An unassigned desktop conversation cannot inherit directory bindings');
            continue;
        }
        assert.deepEqual(scope?.spaceIds,['shared'],agentId);
        assert.equal(scope?.agentType,agentId);
        owners.add(scope!.id);
    }
    assert.equal(owners.size,profiles.filter(p => p.agentId !== 'antigravity-app').length);
});

test('verified Codex CLI inherits another Agent’s directory without a Desktop assignment', t => {
    const {store,root,home} = fixture(t);
    const claude = store.bindProject('repo',root,'shared','https://example.test','claude-code');
    configureAgent(home,'codex-cli');
    store.codexProjects.cliRoot = id => id === 'cli' ? root : undefined;
    const session = store.registerSession({agentType:'codex-cli',cwd:root,nativeSessionId:'cli'});
    const scope = store.memory.forSession(session);
    assert.deepEqual(scope?.spaceIds,['shared']);
    assert.notEqual(scope!.id,claude.scopeId);
    assert.equal(store.memory.resolve('codex-cli',root,true,'unverified'),undefined);
    store.unbind(scope!.id,'shared');
    assert.deepEqual(store.binding(claude.scopeId)?.spaceIds,[]);
});

test('upgrading split directory bindings retains original boundaries and queued targets', t => {
    const {store,root,path,home} = fixture(t);
    const a = store.bindProject('repo',root,'one','https://example.test','claude-code');
    const b = store.bindProject('repo',root,'two','https://example.test','cursor-cli');
    store.db.prepare('DELETE FROM bindings WHERE (objectId=? AND spaceId=?) OR (objectId=? AND spaceId=?)')
        .run(a.scopeId,'two',b.scopeId,'one');
    const original = store.rows('SELECT objectId,spaceId,boundAt FROM bindings');
    const session = store.registerSession({agentType:'claude-code',cwd:root,nativeSessionId:'session'});
    const turn = store.startTurn(session.id,'old');
    const timestamp = new Date(Date.now()+1000).toISOString();
    store.capture(session.id,[{sourceId:'message',nativeTurnId:'old',raw:{role:'user',content:'hello',timestamp}}]);
    assert.deepEqual(store.uploads.live(session,turn.id),['one']);
    const upgraded = new Store(path,undefined,home);
    try {
        for (const {objectId,spaceId,boundAt} of original) {
            assert.deepEqual(upgraded.binding(String(objectId))?.spaceIds.sort(),['one','two']);
            assert.deepEqual(upgraded.rows('SELECT DISTINCT boundAt FROM bindings WHERE spaceId=?',String(spaceId)),[{boundAt}]);
        }
        assert.deepEqual(upgraded.uploads.live(session,turn.id),['one']);
    } finally { upgraded.close(); }
});

test('Codex independent CLI chats inherit only a unique bound directory, with their own trace project', t => {
    const {store,home,root} = fixture(t);
    const desktop = codexProject(store,root,['desktop']);
    const binding = store.bindProject('test',root,'memory','https://example.test','codex-cli','',false,desktop);
    const global = new DatabaseSync(join(home,'.codex/.codex-global-state.sqlite'));
    global.prepare("INSERT INTO settings VALUES('global','projectless-thread-ids',?)").run(JSON.stringify(['outside']));
    global.close();
    const state = new DatabaseSync(join(home,'.codex/state_5.sqlite'));
    state.exec('CREATE TABLE threads(id TEXT PRIMARY KEY,source TEXT,cwd TEXT)');
    for (const thread of ['cli','outside','other-desktop','conflict'])
        state.prepare('INSERT INTO threads VALUES(?,?,?)').run(thread,thread==='other-desktop'?'vscode':'cli',root);
    state.close();
    const register = (nativeSessionId:string) => store.registerSession({agentType:'codex-cli',cwd:root,nativeSessionId});
    const cli = register('cli'), app = register('desktop');
    assert.equal(store.memory.forSession(cli)?.id,binding.scopeId);
    assert.equal(store.memory.forSession(app)?.id,binding.scopeId);
    assert.notEqual(store.row('SELECT projectId FROM tasks WHERE id=?',cli.taskId)?.projectId,binding.id);
    assert.ok(store.row('SELECT projectId FROM tasks WHERE id=?',cli.taskId)?.projectId);
    for (const id of ['outside','other-desktop']) assert.equal(store.memory.forSession(register(id)),undefined);
    const second = codexProject(store,root,['second'],'Other','other');
    store.bindProject('Other',root,'other','https://example.test','codex-cli','',false,second);
    assert.equal(store.memory.forSession(register('conflict')),undefined);
    assert.throws(() => store.creation.observe({agentType:'codex-cli',cwd:root,nativeSessionId:'conflict',event:'turn-start',turnKey:'one'}),/多个项目/);
    assert.equal(store.memory.forSession(register('desktop'))?.id,binding.scopeId);
    assert.deepEqual(store.memory.forSession(register('desktop'))?.spaceIds,['memory','other']);
    assert.deepEqual(store.memory.forSession(register('second'))?.spaceIds,['memory','other']);
});

test('migration records existing directories once and never trusts a recreated missing legacy path', t => {
    const home = mkdtempSync(join(tmpdir(),'memos-upgrade-'));
    const path = join(home,'memory.sqlite'), root = join(home,'repo'), old = join(home,'missing');
    mkdirSync(root);
    const legacy = new DatabaseSync(path);
    legacy.exec('CREATE TABLE projects(id TEXT PRIMARY KEY,name TEXT NOT NULL,root TEXT NOT NULL,createdAt TEXT NOT NULL)');
    const insert = legacy.prepare("INSERT INTO projects VALUES(?,'legacy',?,'2025-01-01')");
    insert.run('present',root);
    insert.run('absent',old);
    legacy.close();
    const migrated = new Store(path,undefined,home);
    const before = migrated.rows('SELECT * FROM projects ORDER BY id');
    migrated.close();
    renameSync(root,join(home,'new'));
    mkdirSync(old);
    const reopened = new Store(path,undefined,home);
    t.after(() => { reopened.close(); rmSync(home,{recursive:true,force:true}); });
    assert.deepEqual(reopened.rows('SELECT * FROM projects ORDER BY id'),before);
    assert.equal(reopened.projectForDirectory(join(home,'new'))?.id,'present');
    assert.throws(() => reopened.projectForDirectory(old), /目录/);
});

test('a rename preserves the active host, historical paths, original message time and upload receipts', t => {
    const {store,root,moved} = fixture(t);
    const agentType = 'claude-code', host = {agentType,nativeSessionId:'previous',cwd:root};
    const target = store.bindProject('project',root,'space','https://example.test',agentType);
    const session = store.registerSession(host);
    const {createContext} = store.creation.observe({...host,event:'turn-start',nativeTurnId:'one'});
    const turn = store.startTurn(session.id,'one');
    const chat_time = new Date().toISOString();
    store.capture(session.id,[{sourceId:'original',nativeTurnId:'one',raw:{role:'user',content:'hello',timestamp:chat_time},message:{role:'user',content:'hello',chat_time}}]);
    for (const uploaded of [0,1]) store.db.prepare(`INSERT INTO batches(id,sessionId,objectId,spaceIds,messages,status,uploaded,attempts,taskId,createdAt)
        VALUES(?,?,?,'["space"]','[]',?,?,1,?,?)`).run('snapshot-'+uploaded,session.id,target.scopeId,uploaded?'accepted':'pending',uploaded,'receipt-'+uploaded,chat_time);
    const snapshot = () => ['tasks','sessions','turns','traces','batches','bindings','capture_windows'].map(table => store.rows('SELECT * FROM '+table));
    const before = snapshot();
    assert.equal(before[3]?.length,1);
    assert.ok(JSON.stringify(before[3]).includes(chat_time));
    assert.ok(turn.id);
    renameSync(root,moved);
    assert.equal(store.projectForDirectory(moved)?.id,target.id);
    assert.equal(store.creation.get(createContext)?.cwd,moved);
    assert.deepEqual(snapshot(),before);
    assert.equal(store.memory.forSession(session)?.id,target.scopeId);
    mkdirSync(root);
    assert.equal(store.memory.forSession(session),undefined);
    assert.equal(store.memory.resolve(agentType,root),undefined);
});

test('a verified CLI can repair a stale Desktop root without reviving unbound access or losing its trace project', t => {
    const {store,root,moved,home} = fixture(t);
    const desktop = codexProject(store,root,['desktop']);
    const target = store.bindProject('project',root,'space','https://example.test','codex-cli','',false,desktop);
    const db = new DatabaseSync(join(home,'.codex/state_5.sqlite'));
    db.exec('CREATE TABLE threads(id TEXT PRIMARY KEY,source TEXT,cwd TEXT)');
    db.prepare("INSERT INTO threads VALUES('cli','cli',?)").run(moved);
    db.close();
    renameSync(root,moved);
    const cli = store.registerSession({agentType:'codex-cli',nativeSessionId:'cli',cwd:moved});
    assert.equal(store.memory.forSession(cli)?.id,target.scopeId);
    assert.equal(store.memory.get(target.scopeId)?.root,moved);
    const trace = () => store.row('SELECT projectId FROM tasks WHERE id=?',cli.taskId)?.projectId;
    const id = trace();
    assert.ok(id && id !== target.id);
    store.unbind(target.scopeId,'space');
    store.syncCodexAssignments();
    assert.equal(store.memory.forSession(cli),undefined);
    assert.equal(trace(),id);
});

test('the lifecycle reuses a moved binding and blocks replacement before automatic creation', async t => {
    const home = mkdtempSync(join(tmpdir(),'memos-lifecycle-'));
    const root = join(home,'project'), moved = join(home,'renamed');
    mkdirSync(root);
    const service = new PluginService(join(home,'data'),{home,codexRoots:[]});
    t.after(async () => { await service.stop(); rmSync(home,{recursive:true,force:true}); });
    service.configure({apiKey:'test-key'});
    const agentType = 'deepseek-harness';
    const target = service.store.bindProject('project',root,'space',service.config.value.baseUrl,agentType);
    const calls:string[] = [];
    service.cloud.call = async endpoint => { calls.push(endpoint); throw new Error('unexpected cloud request'); };
    const turn = (cwd:string,nativeSessionId:string) => service.createContext({agentType,cwd,nativeSessionId,event:'turn-start',turnKey:'turn'});
    renameSync(root,moved);
    const token = await turn(moved,'new');
    const result = await service.projectSpacesDialog({context:token.createContext});
    assert.equal(result.data?.root,moved);
    assert.deepEqual(result.data?.spaces.map(space => space.spaceId),['space']);
    renameSync(moved,root);
    mkdirSync(moved);
    await assert.rejects(turn(moved,'replacement'),/替换/);
    assert.deepEqual(calls,[]);
    assert.equal(service.store.memory.get(target.scopeId)?.root,moved);
    assert.equal(service.store.rows('SELECT * FROM bindings').length,1);
});
