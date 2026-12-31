import assert from 'node:assert/strict';
import { once } from 'node:events';
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { test, type TestContext } from 'node:test';
import { accountSpaces, codexProject, configureAgent, PluginService } from '../helpers/configured-service.ts';
import { writeDoubaoProjects } from '../helpers/doubao-project-cache.ts';
import { profiles } from '../../src/adapters/registry.ts';
import { createLocalServer } from '../../src/server/http.ts';
import { memoryFilters } from '../../src/server/memory-browser.ts';

const agent = 'qwenwork-cn';

function fixture(t: TestContext) {
    const home = mkdtempSync(join(tmpdir(), 'qwen-projects-'));
    const data = join(home, 'Library/Application Support/QwenWorkCN/data');
    mkdirSync(data, { recursive: true });
    const db = new DatabaseSync(join(data, 'agents.db'));
    const service = new PluginService(join(home, 'plugin'), { home, codexRoots: [] });
    t.after(async () => { db.close(); await service.stop(); rmSync(home, { recursive: true }); });
    configureAgent(home, agent);
    service.configure({apiKey:'fixture'});
    db.exec(`CREATE TABLE local_projects(id TEXT, name TEXT, root_paths TEXT, deleted_at INTEGER);
        CREATE TABLE chats(id TEXT, name TEXT, worktree_path TEXT, local_project_id TEXT, chat_type TEXT DEFAULT 'task', deleted_at INTEGER, archived_at INTEGER);`);
    const task = join(home, '.qwenworkcn/workspace/account/task-workspaces/mw123');
    db.prepare("INSERT INTO chats(id,worktree_path) VALUES('task',?)").run(task);
    return { service, db, task };
}

test('QwenWork lists custom projects once per root and names independent tasks separately', async t => {
    const { service, db, task } = fixture(t);
    db.exec(`INSERT INTO local_projects VALUES('p','pm测试','["/work","/second"]',NULL),('deleted','旧项目','["/deleted"]',1);
        INSERT INTO chats(id,name,worktree_path,local_project_id) VALUES
        ('a','第一个会话','/work','p'),('b','第二个会话','/work','p'),('c','日常任务','/work',NULL);
        UPDATE chats SET name='旅游规划' WHERE id='task';`);
    const names = async () => new Map((await service.projects(agent, true)).map(project => [project.root, project.name]));
    assert.deepEqual(await names(), new Map([['/work','pm测试'],['/second','pm测试'],[task,'旅游规划']]));
    db.exec("UPDATE chats SET deleted_at=1 WHERE id='task'; UPDATE local_projects SET name='新分组' WHERE id='p'");
    assert.deepEqual(await names(), new Map([['/work','新分组'],['/second','新分组']]));
    assert.equal(service.store.rows('SELECT * FROM projects').length, 0);
});

test('background project names resume at the next Agent when capture and titles fill both slots', async t => {
    const { service, db, task } = fixture(t);
    const { io, projectNames } = service;
    configureAgent(service.store.home!, 'claude-code');
    db.exec("UPDATE chats SET name='新名称'");
    const catalog = projectNames.catalog.bind(projectNames);
    const visited: string[] = [];
    let release!: () => void;
    const busy = new Promise<void>(resolve => { release = resolve; });
    const jobs: Promise<void>[] = [];
    t.mock.method(projectNames, 'catalog', async (id: string, refresh: boolean) => {
        visited.push(id);
        const result = await catalog(id, refresh);
        if (visited.length === 1)
            for (const op of ['capture.codex-cli', 'titles']) jobs.push(io.run(op, () => busy, 'poll'));
        return result;
    });
    try {
        await projectNames.refreshIfDue();
        assert.equal(io.diagnostics().rejected, 0);
        assert.equal(visited.length, 1);
    } finally {
        release();
        await Promise.all(jobs);
    }
    await projectNames.refreshIfDue();
    assert.deepEqual(visited.sort(), ['claude-code', agent]);
    assert.equal(projectNames.cachedName(agent, task), '新名称');
});

test('QwenWork late title and manual rename keep raw name, binding and other Agent intact', async t => {
    const { service, db, task } = fixture(t);
    const { store } = service;
    const { id, scopeId } = store.bindProject('mw123',task,'space',service.config.value.baseUrl,agent,'云端名称');
    const other = store.bindProject('mw123',task,'other',service.config.value.baseUrl,'claude-code');
    const binding = store.binding(scopeId);
    assert.equal((await service.projects(agent))[0]?.name,'mw123');
    db.exec("UPDATE chats SET name='旅游规划'");
    await service.projectNames.refresh();
    assert.equal(store.memory.get(scopeId)?.name,'旅游规划');
    db.exec("UPDATE chats SET name='北京行程'");
    assert.equal((await service.projects(agent,true))[0]?.name,'北京行程');
    assert.equal(store.memory.get(scopeId)?.name,'北京行程');
    assert.equal(store.memory.get(other.scopeId)?.name,'mw123');
    assert.equal((await service.sessionIndex()).projects[0]?.name, 'mw123');
    assert.equal(memoryFilters(service).projects[0]?.name, 'mw123');
    assert.equal(store.row('SELECT name FROM projects WHERE id=?',id)?.name,'mw123');
    assert.deepEqual(store.binding(scopeId),binding);
    db.exec("UPDATE chats SET name='  '");
    assert.equal((await service.projects(agent,true))[0]?.name,'北京行程');
    db.exec('DROP TABLE chats');
    assert.equal((await service.projects(agent,true))[0]?.name,'北京行程');
});

test('QwenWork binding after title discovery keeps the directory name and shows the local label in memory filters', async t => {
    const { service, task } = fixture(t);
    const project = service.store.bindProject('旅游规划',task,'space',service.config.value.baseUrl,agent);
    assert.equal(service.store.row('SELECT name FROM projects WHERE id=?',project.id)?.name,'mw123');
    assert.equal(memoryFilters(service).projects[0]?.name,'旅游规划');
    assert.equal((await service.sessionIndex()).projects[0]?.name, '旅游规划');
    assert.equal(service.state().projects[0]?.name, '旅游规划');
});

test('QwenWork first turn picks up a generated title without waiting for the next sweep', async t => {
    const { service, db, task } = fixture(t);
    const event = { agentType: agent, nativeSessionId: 'session', nativeTurnId: 'qwenwork-cn:user:question', cwd: task, raw: {} };
    const timestamp = new Date().toISOString();
    const records = ['user','assistant'].map((role,index) => {
        const uuid = index ? 'answer' : 'question';
        return { sourceId: uuid, raw: { uuid, type: role, sessionId: 'session', promptId: 'prompt', timestamp, message: { role, content: uuid } } };
    });
    await service.event({ ...event, event: 'turn-start', records: records.slice(0,1) });
    assert.equal(service.bindingState()[0]?.name, 'mw123');
    db.exec("UPDATE chats SET name='首轮标题'");
    await service.event({ ...event, event: 'turn-end', records });
    await t.waitFor(() => assert.equal(service.bindingState()[0]?.name, '首轮标题'));
    const traces = service.store.rows('SELECT message FROM traces');
    assert.deepEqual(traces.map(row => JSON.parse(String(row.message)).chat_time), [timestamp, timestamp]);
    assert.equal(service.store.rows('SELECT * FROM bindings').length, 0);
});

test('the background sweep also follows project renames outside QwenWork', async t => {
    const { service, task } = fixture(t);
    const home = service.store.home!;
    const directory = join(home, '.workbuddy');
    mkdirSync(directory);
    const native = new DatabaseSync(join(directory, 'workbuddy.db'));
    t.after(() => native.close());
    native.exec(`CREATE TABLE spaces(name,primary_folder_path,create_folder_path,status,deleted_at,transport)`);
    native.prepare("INSERT INTO spaces VALUES('设计',?,NULL,'active',-1,'local')").run(task);
    const { scopeId } = service.store.bindProject('mw123', task, 'workbuddy-space', service.config.value.baseUrl, 'workbuddy');
    await service.projectNames.refresh();
    assert.equal(service.store.memory.get(scopeId)?.name, '设计');
    native.exec("UPDATE spaces SET name='设计二组'");
    await service.projectNames.refresh();
    assert.equal(service.store.memory.get(scopeId)?.name, '设计二组');
});

test('Viewer refreshes the binding list even before an Agent is selected', async t => {
    const { service, db, task } = fixture(t);
    service.store.bindProject('mw123', task, 'space', service.config.value.baseUrl, agent);
    const server = createLocalServer(service);
    server.listen(0, '127.0.0.1');
    await once(server, 'listening');
    t.after(() => { server.closeAllConnections(); server.close(); });
    const address = server.address();
    assert.ok(address && typeof address !== 'string');
    const base = 'http://127.0.0.1:' + address.port;
    db.exec("UPDATE chats SET name='绑定列表新标题'");
    const bindings = await (await fetch(base + '/api/bind')).json() as {name:string}[];
    assert.equal(bindings[0]?.name, '绑定列表新标题');
    db.exec("UPDATE chats SET name='工作目录新标题'");
    const projects = await (await fetch(base + '/api/projects?agentType=qwenwork-cn&refresh=1')).json() as {name:string}[];
    assert.equal(projects[0]?.name, '工作目录新标题');
    assert.equal(service.bindingState()[0]?.name, '工作目录新标题');
});

test('a background rename follows the Codex project ID when two projects share a root', async t => {
    const { service } = fixture(t);
    const { store } = service;
    const bind = (id: string) => store.bindProject(id, '/shared', 'space-' + id, service.config.value.baseUrl,
        'codex-cli', '', false, codexProject(store, '/shared', [], id, id));
    const first = bind('first'), second = bind('second');
    codexProject(store, '/shared', [], 'Renamed', 'second');
    await service.projectNames.refresh();
    assert.equal(store.memory.get(first.scopeId)?.name, 'first');
    assert.equal(store.memory.get(second.scopeId)?.name, 'Renamed');
});

test('an unregistered task keeps its last title during a catalog outage and disappears on confirmed deletion', async t => {
    const { service, db, task } = fixture(t);
    const logs = join(service.store.home!, '.qwenworkcn/projects/task');
    mkdirSync(logs, { recursive: true });
    writeFileSync(join(logs, 't.jsonl'), JSON.stringify({type:'user', cwd:task}) + '\n');
    const names = async () => (await service.projects(agent, true)).map(project => project.name);
    db.exec("UPDATE chats SET name='旅游规划'");
    assert.deepEqual(await names(), ['旅游规划']);
    db.exec('ALTER TABLE chats RENAME TO unavailable');
    assert.deepEqual(await names(), ['旅游规划']);
    db.exec('ALTER TABLE unavailable RENAME TO chats; UPDATE chats SET deleted_at=1');
    assert.deepEqual(await names(), []);
    assert.equal(service.store.rows('SELECT * FROM projects').length, 0);
});

test('concurrent project lookups share one native read and a binding refresh supplies the dropdown', async t => {
    const { service, db } = fixture(t);
    db.exec("UPDATE chats SET name='第一版'");
    const prepare = t.mock.method(DatabaseSync.prototype, 'prepare');
    const reads = () => prepare.mock.calls.filter(call => String(call.arguments[0]).includes('FROM local_projects p')).length;
    const results = await Promise.all([service.projects(agent,true), service.projects(agent,true)]);
    assert.deepEqual(results[0], results[1]);
    assert.equal(reads(), 1);
    db.exec("UPDATE chats SET name='第二版'");
    await service.projectNames.refresh();
    assert.equal((await service.projects(agent))[0]?.name, '第二版');
    assert.equal(reads(), 2);
});

test('the name sweep visits every installed adapter and never uses a session title for a shared directory', async t => {
    const { service, db, task } = fixture(t);
    const { store } = service;
    db.exec("UPDATE chats SET name='独立任务'");
    const sessions = profiles.filter(p => p.agentId !== 'codex-cli').map(({agentId}) => {
        configureAgent(store.home!, agentId);
        return store.registerSession({agentType:agentId, nativeSessionId:agentId, cwd:task, title:'会话名称'});
    });
    configureAgent(store.home!, 'codex-cli');
    const catalog = t.mock.method(service.projectNames, 'catalog');
    await service.projectNames.refresh();
    assert.deepEqual(new Set(catalog.mock.calls.map(call => call.arguments[0])), new Set(profiles.map(p => p.agentId)));
    for (const session of sessions) {
        if (session.agentType === 'antigravity-app') assert.equal(store.memory.get(session.objectId), undefined);
        else assert.equal(store.memory.get(session.objectId)?.name, session.agentType === agent ? '独立任务' : 'mw123',session.agentType);
        assert.equal(store.session(session.id)?.title,'会话名称');
    }
});

test('registered titles survive restart when the host database is unavailable', async t => {
    const { service, db, task } = fixture(t);
    const home = service.store.home!;
    const { scopeId } = service.store.bindProject('mw123', task, 'space', service.config.value.baseUrl, agent);
    db.exec("UPDATE chats SET name='重启前的标题'");
    await service.projectNames.refresh();
    await service.stop();
    db.exec('DROP TABLE chats');
    const restarted = new PluginService(join(home,'plugin'), { home, codexRoots: [] });
    try {
        assert.equal((await restarted.projects(agent,true))[0]?.name, '重启前的标题');
        assert.equal(restarted.store.memory.get(scopeId)?.name, '重启前的标题');
        assert.deepEqual(restarted.store.binding(scopeId)?.spaceIds,['space']);
    } finally { await restarted.stop(); }
});

test('Grok, Doubao and both OpenCode versions follow native renames without changing the shared directory', async t => {
    const { service } = fixture(t);
    const home = service.store.home!;
    const grok = join(home,'Library/Application Support/Cursor/User/globalStorage');
    const openCode = join(home,'.local/share/opencode');
    mkdirSync(grok, { recursive:true });
    mkdirSync(openCode, { recursive:true });
    const sidebar = new DatabaseSync(join(grok,'state.vscdb'));
    const repos = [1,2].map(major => {
        const database=join(openCode,'v'+major+'.db');
        const path=join(home,'config-v'+major,'plugins/memos-project-memory.ts');
        writeFileSync(join(home,'.memos-project-memory/adapters/opencode-v'+major+'.json'),
            JSON.stringify({installed:true,database,files:[{path,hash:'test'}]}));
        const db=new DatabaseSync(database);
        db.exec("CREATE TABLE project(id,name,worktree,time_updated); INSERT INTO project VALUES('p',NULL,'/repo',1)");
        db.exec(major===1
            ? 'CREATE TABLE session(id,version,project_id,directory,parent_id); CREATE TABLE message(id,session_id,time_created,data)'
            : 'CREATE TABLE session_v2(id,version,project_id,directory,parent_id); CREATE TABLE session_message(id,session_id,type,seq,time_created,data)');
        return db;
    });
    t.after(() => { sidebar.close(); repos.forEach(db=>db.close()); });
    sidebar.exec('CREATE TABLE ItemTable(key TEXT PRIMARY KEY,value TEXT)');
    const agents = ['grok-build','doubao-work','opencode-v1','opencode-v2'];
    const scopes = agents.map(id => service.store.bindProject('repo','/repo',id,service.config.value.baseUrl,id).scopeId);
    for (const suffix of ['一','二']) {
        await writeDoubaoProjects(home,[{root:'/repo',name:'豆包'+suffix}]);
        sidebar.prepare("INSERT OR REPLACE INTO ItemTable VALUES('cursor/glass.additionalProjects',?)")
            .run(JSON.stringify([{ id:'g',type:'workspace',name:'Grok'+suffix,workspaceIdentifier:{uri:{scheme:'file',fsPath:'/repo'}} }]));
        repos.forEach((db,i)=>db.prepare('UPDATE project SET name=?').run('OpenCode'+(i+1)+suffix));
        await service.projectNames.refresh();
        assert.deepEqual(scopes.map(id => service.store.memory.get(id)?.name), ['Grok','豆包','OpenCode1','OpenCode2'].map(name => name+suffix));
    }
    repos[0].exec('UPDATE project SET name=NULL');
    await service.projectNames.refresh();
    assert.equal(service.store.memory.get(scopes[2]!)?.name,'OpenCode1二');
    assert.equal(service.store.memory.get(scopes[3]!)?.name,'OpenCode2二');
    assert.equal(service.store.projectForDirectory('/repo')?.name,'repo');
});

test('QwenWork project name follows the project only while several tasks change titles', async t => {
    const { service, db, task } = fixture(t);
    db.prepare("INSERT INTO local_projects VALUES('p','pm测试',?,NULL)").run(JSON.stringify([task]));
    db.exec("UPDATE chats SET local_project_id='p', name='任务一'");
    db.prepare("INSERT INTO chats(id,name,worktree_path,local_project_id) VALUES('another','任务二',?,'p')").run(task);
    const { scopeId } = service.store.bindProject('mw123',task,'space',service.config.value.baseUrl,agent);
    const check = async (expected: string) => {
        await service.projectNames.refresh();
        assert.deepEqual((await service.projects(agent)).map(p => p.name), [expected]);
        assert.equal(service.store.memory.get(scopeId)?.name, expected);
        assert.equal(service.bindingState()[0]?.name, expected);
    };
    await check('pm测试');
    db.exec("UPDATE chats SET name='任务二改名' WHERE id='another'");
    await check('pm测试');
    db.exec("UPDATE local_projects SET name='新项目名'; UPDATE chats SET name='任务一改名' WHERE id='task'");
    await check('新项目名');
    db.exec("UPDATE chats SET deleted_at=1 WHERE id='another'; UPDATE chats SET name='只剩一个任务'");
    await check('新项目名');
});

test('the 30 second project name refresh works without Codex and while Codex capture is blocked', async t => {
    const { service, db, task } = fixture(t);
    accountSpaces(service);
    assert.equal(service.store.memory.configured('codex-cli'), false);
    const session = service.store.registerSession({ agentType:agent, nativeSessionId:'q', cwd:task });
    let release!: () => void;
    const blocked = new Promise<void>(resolve => { release = resolve; });
    const capture = t.mock.method(service.codex, 'flush', async () => { await blocked; return false; });
    t.mock.timers.enable({apis:['Date','setInterval'],now:Date.now()});
    const title = () => service.store.memory.get(session.objectId)?.name;
    try {
        db.exec("UPDATE chats SET name='开始'");
        service.start();
        t.mock.timers.tick(1000);
        await t.waitFor(() => assert.equal(capture.mock.callCount(),1));
        assert.equal(title(),'开始');
        db.exec("UPDATE chats SET name='延迟改名'");
        t.mock.timers.tick(29_999);
        await new Promise(resolve => setImmediate(resolve));
        assert.equal(title(),'开始');
        t.mock.timers.tick(1);
        await new Promise(resolve => setImmediate(resolve));
        assert.equal(title(),'延迟改名');
    } finally { release(); }
});

test('running only a Codex capture or a session title refresh never reads other project catalogs', async t => {
    const { service, db, task } = fixture(t);
    const session = service.store.registerSession({ agentType:agent, nativeSessionId:'q', cwd:task });
    db.exec("UPDATE chats SET name='等待项目刷新'");
    await service.codex.flush();
    await service.refreshSessionTitles();
    assert.equal(service.store.memory.get(session.objectId)?.name,'mw123');
});
