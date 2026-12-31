import { DatabaseSync } from 'node:sqlite';
import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, mkdir, writeFile, rm, appendFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { fileURLToPath } from 'node:url';
import { PluginService } from '../../src/server/service.ts';
import { createLocalServer } from '../../src/server/http.ts';
import { installAdapter } from '../../src/adapters/installer.ts';
import { DoubaoHost } from '../../src/adapters/doubao-work/host.ts';
import { ack, metadata, lifecycle, logName } from '../helpers/doubao-log.ts';
import { mkdtempSync, rmSync } from 'node:fs';
import { accountSpaces, PluginService as ConfiguredPluginService, configureAgent } from '../helpers/configured-service.ts';
import { createServer, type Server } from 'node:http';

// automatic-space
{
  async function fixture(t: TestContext) {
    const home = await mkdtemp(join(tmpdir(), 'pm-automatic-space-'));
    const roots = join(home, '.codex/sessions'), root = join(home, 'project'), data = join(home, 'data');
    await mkdir(roots, { recursive: true }); await mkdir(root);
    await installAdapter('codex-cli', { home });
    const desktop = new DatabaseSync(join(home, '.codex/.codex-global-state.sqlite'));
    desktop.exec('CREATE TABLE settings(scope TEXT,key TEXT,value TEXT,PRIMARY KEY(scope,key))');
    const save = desktop.prepare("INSERT OR REPLACE INTO settings VALUES('global',?,?)");
    save.run('local-projects', JSON.stringify({project:{name:'project',rootPaths:[root]}}));
    const assignments: Record<string,unknown> = {};
    t.after(() => desktop.close());
    let service = new PluginService(data, { home, codexRoots: [roots] });
    let creations = 0;
    const uploads: { session: string; messages: any[]; spaces: string[] }[] = [];
    let create = async () => ({ space_id: 'automatic-space' });
    function configure() {
      service.configure({ baseUrl: 'https://fixture.invalid/api/openmem/v1', apiKey: 'fixture-key', historyLookback: { count: 1, unit: 'days' }, historyTurnLimit: 2 }); accountSpaces(service, 'existing', 'other-space', 'automatic-space');
      service.cloud.call = async (endpoint, input: any) => {
        if (endpoint === 'create/space') { creations++; assert.deepEqual(input, { space_name: 'project' }); return await create() as any; }
        if (endpoint === 'get/memory') return { topic_detail_list: [] } as any;
        if (endpoint === 'get/status') return { status: 'completed', memory_views: { project: { memory_ids: [] } } } as any;
        assert.equal(endpoint, 'add/message');
        uploads.push({ session: input.conversation_id, messages: input.messages, spaces: input.space_ids });
        return { success: true, task_id: 'task-' + uploads.length } as any;
      };
    }
    configure();
    t.after(async () => { await service.stop(); await rm(home, { recursive: true, force: true }); });
    const time = (offset: number) => new Date(Date.now() + offset).toISOString();
    const row = (type: string, payload: object, timestamp: string) => JSON.stringify({ type, payload, timestamp }) + '\n';
    const turn = (key: string, at: string, complete = true) => row('event_msg', { type: 'task_started', turn_id: key }, at)
      + row('response_item', { type: 'message', id: key + '-u', role: 'user', content: key + ' question' }, at)
      + (complete ? row('response_item', { type: 'message', id: key + '-a', role: 'assistant', phase: 'final_answer', content: key + ' answer' }, at)
        + row('event_msg', { type: 'task_complete', turn_id: key }, at) : '');
    async function session(id: string, cwd: string, turns: string) {
      if (cwd === root) assignments[id] = {projectKind:'local',projectId:'project'};
      save.run('thread-project-assignments', JSON.stringify(assignments));
      const path = join(roots, 'rollout-' + id + '.jsonl');
      await writeFile(path, row('session_meta', { id, cwd, source: 'cli' }, time(-2 * 86400000)) + turns);
      return path;
    }
    const identity = (id: string, key = 'current') => ({ agentType: 'codex-cli', nativeSessionId: id, cwd: '/wrong/tool/cwd',
      event: 'turn-start', nativeTurnId: key, createdAt: time(0) });
    async function drain() { for (let i = 0; i < 10; i++) await service.sync(); }
    async function hook(id: string, path: string) {
      const local = createLocalServer(service); local.listen(0, '127.0.0.1'); await once(local, 'listening');
      const address = local.address(); assert.ok(address && typeof address !== 'string');
      try {
        const entry = fileURLToPath(new URL('../../src/adapters/codex-cli/index.ts', import.meta.url));
        const child = spawn(process.execPath, [entry, 'UserPromptSubmit'], { env: { PATH: process.env.PATH,
          MEMOS_PM_URL: `http://127.0.0.1:${address.port}`, MEMOS_PM_DATA_DIR: data }, stdio: ['pipe', 'pipe', 'pipe'] });
        let output = '', error = '';
        child.stdout.on('data', chunk => { output += chunk; }); child.stderr.on('data', chunk => { error += chunk; });
        child.stdin.end(JSON.stringify({ session_id: id, turn_id: 'current', cwd: '/wrong/tool/cwd', transcript_path: path, hook_event_name: 'UserPromptSubmit' }));
        const [code] = await once(child, 'close'); assert.equal(code, 0, error); assert.ok(output);
      } finally { await new Promise<void>(resolve => local.close(() => resolve())); }
    }
    return { home, roots, root, time, row, turn, session, identity, uploads, drain, hook,
      get service() { return service; }, get creations() { return creations; },
      setCreate(fn: typeof create) { create = fn; },
      async reopen() { await service.stop(); service = new PluginService(data, { home, codexRoots: [roots] }); configure(); } };
  }

  test('Cursor uses the Claude directory Space on first lookup and startup, then Viewer unbinds both', async t => {
    const f = await fixture(t);
    await installAdapter('claude-code', { home: f.home });
    await installAdapter('cursor-cli', { home: f.home });
    const store = f.service.store;
    const claude = store.bindProject('project', f.root, 'existing', f.service.config.value.baseUrl, 'claude-code');
    const cursor = store.memory.resolve('cursor-cli', f.root);
    assert.deepEqual(cursor?.spaceIds, ['existing']);
    assert.notEqual(cursor!.id, claude.scopeId);
    await f.service.createContext({agentType:'cursor-cli', nativeSessionId:'cursor', cwd:f.root, event:'turn-start', nativeTurnId:'one'});
    assert.equal(f.creations, 0);
    f.service.unbind(cursor!.id, 'existing');
    for (const id of [claude.scopeId, cursor!.id]) assert.deepEqual(store.binding(id)?.spaceIds, []);
  });

  test('the same directory and Space ID on different cloud connections remain independent', async t => {
    const f = await fixture(t);
    const {store,config} = f.service;
    configureAgent(f.home,'cursor-cli');
    const first = store.bindProject('project',f.root,'existing',config.value.baseUrl,'claude-code');
    f.service.configure({apiKey:'other-account'});
    assert.equal(store.memory.resolve('cursor-cli',f.root),undefined);
    const second = store.bindProject('project',f.root,'existing',config.value.baseUrl,'cursor-cli');
    f.service.unbind(second.scopeId,'existing');
    assert.deepEqual(store.binding(first.scopeId)?.spaceIds,['existing']);
    assert.deepEqual(store.binding(second.scopeId)?.spaceIds,[]);
  });

  test('adding a Space schedules each directory Agent once and unbind removes both jobs', async t => {
    const f = await fixture(t);
    const {store,config} = f.service;
    const a = store.bindProject('project',f.root,'existing',config.value.baseUrl,'claude-code');
    const b = store.memory.ensure(a.id,'cursor-cli');
    const bind = () => f.service.bindProject({root:f.root,spaceId:'other-space',agentType:'cursor-cli'});
    await bind();
    await bind();
    const jobs = () => store.rows("SELECT scopeId FROM auto_history_jobs WHERE spaceId='other-space'").map(row => row.scopeId).sort();
    assert.deepEqual(jobs(),[a.scopeId,b].sort());
    f.service.unbind(a.scopeId,'other-space');
    assert.deepEqual(jobs(),[]);
  });

  test('two Agents starting in the same directory share one creation and retain distinct scopes', async t => {
    const f = await fixture(t);
    await installAdapter('claude-code', { home: f.home });
    await installAdapter('cursor-cli', { home: f.home });
    const start = (agentType: string) => f.service.createContext({agentType, nativeSessionId:agentType, cwd:f.root, event:'turn-start', nativeTurnId:'one'});
    await Promise.all([start('claude-code'), start('cursor-cli')]);
    assert.equal(f.creations, 1);
    const scopes = ['claude-code','cursor-cli'].map(agent => f.service.store.memory.resolve(agent, f.root));
    assert.notEqual(scopes[0]?.id, scopes[1]?.id);
    for (const scope of scopes) assert.deepEqual(scope?.spaceIds, ['automatic-space']);
  });

  test('another Agent can finish a saved creation receipt after restart without creating again', async t => {
    const f = await fixture(t);
    await installAdapter('claude-code', { home: f.home });
    await installAdapter('cursor-cli', { home: f.home });
    const start = (agentType: string) => f.service.createContext({agentType, nativeSessionId:agentType, cwd:f.root, event:'turn-start', nativeTurnId:'one'});
    f.service.store.db.exec("CREATE TRIGGER fail_bind BEFORE INSERT ON auto_history_jobs BEGIN SELECT RAISE(ABORT,'fixture failure'); END");
    await start('claude-code');
    assert.equal(f.service.store.row('SELECT pendingSpaceId FROM bindings')?.pendingSpaceId, 'automatic-space');
    f.service.store.db.exec('DROP TRIGGER fail_bind');
    await f.reopen();
    await start('cursor-cli');
    assert.equal(f.creations, 1);
    for (const agent of ['claude-code','cursor-cli'])
      assert.deepEqual(f.service.store.memory.resolve(agent, f.root)?.spaceIds, ['automatic-space']);
  });

  test('simultaneous sessions in one project share one durable creation and one history job', { timeout: 3000 }, async t => {
    const f = await fixture(t);
    await f.session('one', f.root, f.turn('one', f.time(-1000), false));
    await f.session('two', f.root, f.turn('two', f.time(-500), false));
    let release!: () => void, started!: () => void;
    const entered = new Promise<void>(resolve => { started = resolve; });
    const waiting = new Promise<void>(resolve => { release = resolve; });
    f.setCreate(async () => { started(); await waiting; return { space_id: 'automatic-space' }; });
    const first = f.service.createContext(f.identity('one', 'one'));
    await entered;
    const second = f.service.createContext(f.identity('two', 'two'));
    release(); await Promise.all([first, second]);
    assert.equal(f.creations, 1);
    assert.equal(f.service.store.rows('SELECT * FROM auto_history_jobs').length, 1);
    assert.equal(f.service.store.memory.resolve('codex-cli', f.root, true, 'one')?.root, f.root);
  });

  test('Codex keeps complete turns local before binding and after automatic Space creation fails', async t => {
    const f = await fixture(t);
    const { store } = f.service;
    const first = f.time(100);
    const path = await f.session('one', f.root, f.turn('first', first));
    await f.service.codex.flush(true);
    assert.equal(store.batches().length, 0);
    assert.equal(f.creations, 0);

    f.setCreate(async () => { throw new Error('fixture creation rejected'); });
    await f.service.createContext(f.identity('one', 'second'));
    assert.equal(f.creations, 1);
    assert.equal(f.service.bindingState()[0]?.bindingStatus, 'unbound');
    const second = f.time(200);
    await appendFile(path, f.turn('second', second));
    await f.service.codex.flush(true);
    await f.drain();
    const times = store.rows('SELECT message FROM traces ORDER BY id').map(row => JSON.parse(String(row.message)).chat_time);
    assert.deepEqual(times, [first, first, second, second]);
    assert.equal(store.batches().length, 0);
    assert.equal(store.rows('SELECT 1 FROM batch_deliveries').length, 0);
    assert.deepEqual(f.uploads, []);
  });

  test('a known created Space survives local binding failure and restart without another creation', async t => {
    const f = await fixture(t);
    await f.session('one', f.root, f.turn('one', f.time(-1000), false));
    f.service.store.db.exec("CREATE TRIGGER fail_auto_history BEFORE INSERT ON auto_history_jobs BEGIN SELECT RAISE(ABORT,'fixture binding failure'); END");
    await f.service.createContext(f.identity('one', 'one'));
    assert.equal(f.creations, 1);
    assert.equal(f.service.store.memory.resolve('codex-cli', f.root, true, 'one'), undefined);
    f.service.store.db.exec('DROP TRIGGER fail_auto_history');
    await f.reopen(); await f.service.createContext(f.identity('one', 'one'));
    assert.equal(f.creations, 1);
    assert.deepEqual(f.service.store.memory.resolve('codex-cli', f.root, true, 'one')?.spaceIds, ['automatic-space']);
    assert.equal(f.service.store.rows('SELECT * FROM auto_history_jobs').length, 1);
  });

  test('Viewer can recover a creation interrupted before a receipt even without another Agent session', async t => {
    const f = await fixture(t);
    const agentType = 'cursor-cli', root = f.root;
    const project = f.service.store.createProject('project', root);
    const scope = f.service.store.memory.ensure(project.id, agentType);
    f.service.store.setCreating(scope, f.service.config.value.baseUrl);
    await f.reopen();
    assert.equal(f.service.store.binding(scope)?.status, 'unbound');
    const bound = await f.service.bindProject({ agentType, root, spaceId: 'existing' });
    assert.equal(bound.scopeId, scope);
    assert.deepEqual(f.service.store.binding(scope)?.spaceIds, ['existing']);
    assert.equal(f.creations, 0);
  });

  test('manual binding waits for in-flight automatic creation and recovers an unknown outcome after restart', async t => {
    const f = await fixture(t);
    await f.session('one', f.root, f.turn('one', f.time(-1000), false));
    const project = { agentType: 'codex-cli', root: f.root, hostProjectId: 'project' };
    let release!: () => void, started!: () => void;
    const entered = new Promise<void>(resolve => { started = resolve; });
    const waiting = new Promise<void>(resolve => { release = resolve; });
    f.setCreate(async () => { started(); await waiting; throw Object.assign(new Error('lost receipt'), { uncertain: true }); });
    const first = f.service.createContext(f.identity('one', 'one'));
    await entered;
    try {
      await assert.rejects(f.service.bindProject({ ...project, spaceId: 'existing' }), /creation is in progress/);
    } finally { release(); await first; }
    await f.reopen();
    const { createContext: context } = await f.service.createContext(f.identity('one', 'one'));
    const state = f.service.bindingState().find(scope => scope.agentType === 'codex-cli');
    assert.equal(state?.bindingStatus, 'unbound');
    const list = await f.service.listSpaces({ scope: 'project' }, context);
    assert.equal((list.data as any).notice, undefined);
    const scope = f.service.store.memory.all().find(item => item.agentType === project.agentType)!;
    f.service.store.db.exec("CREATE TRIGGER reject_history BEFORE INSERT ON auto_history_jobs BEGIN SELECT RAISE(ABORT,'fixture rollback'); END");
    const failed = await f.service.bindDialog({ context, spaceId: 'existing' });
    assert.match(failed.error!.message, /fixture rollback/);
    assert.equal(f.service.store.binding(scope.id)?.status, 'unbound');
    f.service.store.db.exec('DROP TRIGGER reject_history');
    const bound = await f.service.bindDialog({ context, spaceId: 'existing' });
    assert.equal(bound.status, 'BOUND', JSON.stringify(bound));
    assert.equal((await f.service.bindDialog({ context, spaceId: 'existing' })).status, 'ALREADY_BOUND');
    assert.equal(f.service.store.binding(scope.id)?.status, 'bound');
    assert.throws(() => f.service.store.bind(scope.id, 'foreign', 'https://foreign.invalid'), /switch cloud connections/);
    assert.deepEqual(f.service.store.binding(scope.id)?.spaceIds, ['existing']);
    assert.equal(f.service.store.rows('SELECT * FROM bindings WHERE objectId=? AND spaceId IS NULL', scope.id).length, 0);
    assert.equal(f.service.store.rows('SELECT * FROM auto_history_jobs WHERE scopeId=?', scope.id).length, 1);
    const resolved = await f.service.listSpaces({ scope: 'project' }, context);
    assert.equal((resolved.data as any).notice, undefined);
    assert.equal(f.creations, 1);
  });

  for (const uncertain of [true, false]) test(`automatic creation retries only in a new session after ${uncertain ? 'a lost receipt' : 'a rejection'}`, async t => {
    const f = await fixture(t);
    await f.session('one', f.root, f.turn('one', f.time(-1000), false));
    await f.session('two', f.root, f.turn('two', f.time(-500), false));
    f.setCreate(async () => { throw Object.assign(new Error('fixture failure'), { uncertain }); });
    await f.service.createContext(f.identity('one', 'one'));
    assert.equal(f.service.bindingState()[0]?.bindingStatus, 'unbound');
    f.setCreate(async () => ({ space_id: 'retry' }));
    await f.service.createContext(f.identity('one', 'next'));
    await f.reopen();
    await f.service.createContext(f.identity('one', 'one'));
    assert.equal(f.creations, 1);
    await f.service.createContext(f.identity('two', 'two'));
    assert.equal(f.creations, 2);
    assert.deepEqual(f.service.bindingState()[0]?.spaceIds, ['retry']);
    assert.equal(f.service.store.rows('SELECT * FROM auto_space_attempts').length, 0);
    assert.equal(f.service.bindingState()[0]?.bindingStatus, 'bound');
  });

  test('an unknown automatic outcome allows explicit creation in the same session', async t => {
    const f = await fixture(t);
    await f.session('one', f.root, f.turn('one', f.time(-1000), false));
    f.setCreate(async () => { throw new Error('timeout'); });
    const { createContext: context } = await f.service.createContext(f.identity('one', 'one'));
    f.setCreate(async () => ({ space_id: 'manual' }));
    const retry = await f.service.create({ context });
    assert.equal(retry.status, 'CREATED', JSON.stringify(retry));
    assert.deepEqual(f.service.bindingState()[0]?.spaceIds, ['manual']);
    assert.equal(f.creations, 2);
  });

  test('an explicit retry excludes simultaneous automatic and manual requests, then releases on failure', async t => {
    const f = await fixture(t);
    const project = { agentType: 'codex-cli', root: f.root, hostProjectId: 'project' };
    await f.session('one', f.root, f.turn('one', f.time(-1000), false));
    await f.session('two', f.root, f.turn('two', f.time(-500), false));
    f.setCreate(async () => { throw new Error('timeout'); });
    await f.service.createContext(f.identity('one', 'one'));
    let release!: () => void;
    const waiting = new Promise<void>(resolve => { release = resolve; });
    f.setCreate(async () => { await waiting; throw new Error('timeout'); });
    const retry = f.service.bindProject({ ...project, spaceName: 'project' });
    try {
      assert.equal(f.service.bindingState()[0]?.bindingStatus, 'creating');
      await assert.rejects(f.service.bindProject({ ...project, spaceId: 'other' }), /creation is in progress/);
      await f.service.createContext(f.identity('two', 'two'));
      assert.equal(f.creations, 2);
    } finally {
      release();
      await assert.rejects(retry, /can retry or bind an existing Space/);
    }
    assert.equal(f.service.bindingState()[0]?.bindingStatus, 'unbound');
    await f.service.bindProject({ ...project, spaceId: 'existing' });
    assert.equal(f.service.store.rows('SELECT * FROM auto_space_attempts').length, 0);
  });

  test('legacy uncertain placeholders become unbound on restart and allow automatic creation', async t => {
    const f = await fixture(t);
    const project = f.service.store.ensureCodexProject(f.service.store.codexProjects.project('project')!);
    const scope = f.service.store.memory.ensure(project.id, 'codex-cli');
    f.service.store.setCreating(scope, f.service.config.value.baseUrl);
    f.service.store.db.prepare("UPDATE bindings SET status='uncertain' WHERE objectId=?").run(scope);
    await f.reopen();
    assert.equal(f.service.store.binding(scope)?.status, 'unbound');
    await f.session('one', f.root, f.turn('one', f.time(-1000), false));
    await f.service.createContext(f.identity('one', 'one'));
    assert.deepEqual(f.service.store.binding(scope)?.spaceIds, ['automatic-space']);
    assert.equal(f.creations, 1);
  });
}

// automatic-native-space
{
  for (const complete of [true]) test(`installed Doubao initializes a ${complete ? 'just completed' : 'running'} project without a Skill call and ignores historical projects`, async t => {
    const home = await mkdtemp(join(tmpdir(), 'pm-auto-doubao-')), root = join(home, 'current-project');
    await installAdapter('doubao-work', { home });
    const service = new PluginService(join(home, 'data'), { home, codexRoots: [] });
    t.after(async () => { await service.stop(); await rm(home, { recursive: true, force: true }); });
    let creates = 0;
    service.cloud.call = async (endpoint, input) => {
      assert.equal(endpoint, 'create/space'); assert.deepEqual(input, { space_name: 'current-project' }); creates++;
      return { space_id: 'space' } as any;
    };
    service.configure({ baseUrl: 'https://fixture.invalid/api/openmem/v1', apiKey: 'fixture-key' });
    const directory = new DoubaoHost(home).directory;
    await mkdir(directory, { recursive: true });
    const startedAt = Date.now() - 1000;
    await writeFile(join(directory, logName()), ack('10', '20', 1) + metadata('10', root, '30', startedAt) + lifecycle('10', '20', '30')
      + (complete ? lifecycle('10', '20', '30', true) : '')
      + ack('11', '21', 1) + metadata('11', join(home, 'history-only'), '31', startedAt - 1000)
      + lifecycle('11', '21', '31', false, {}, startedAt - 1000) + lifecycle('11', '21', '31', true, {}, startedAt - 500));
    await service.doubao.configure();
    await t.waitFor(() => assert.deepEqual(service.store.memory.resolve('doubao-work', root)?.spaceIds, ['space']));
    assert.equal(creates, 1);
    assert.equal(service.store.memory.resolve('doubao-work', join(home, 'history-only')), undefined);
    assert.equal(service.store.rows('SELECT * FROM auto_history_jobs').length, 1);
  });

  for (const complete of [true]) test(`Prime initializes a ${complete ? 'just completed' : 'running'} session and retains the original user timestamp`, async t => {
    const home = await mkdtemp(join(tmpdir(), 'pm-auto-prime-')), root = join(home, 'current-project');
    await installAdapter('prime-agent', { home });
    const directory = join(home, '.prime/agent/sessions'); await mkdir(directory, { recursive: true });
    const path = join(directory, 'native.jsonl'), time = new Date().toISOString();
    await writeFile(path, [{ type: 'session', id: 'native', cwd: root, rlmDepth: 0 },
      { type: 'message', id: 'user', parentId: null, timestamp: time, message: { role: 'user', content: 'ordinary conversation' } },
    ].map(row => JSON.stringify(row)).join('\n') + '\n');
    await writeFile(join(directory, 'old.jsonl'), JSON.stringify({ type: 'session', id: 'old', cwd: join(home, 'history-only'), rlmDepth: 0 }) + '\n');
    const service = new PluginService(join(home, 'data'), { home, codexRoots: [] });
    t.after(async () => { await service.stop(); await rm(home, { recursive: true, force: true }); });
    service.configure({ baseUrl: 'https://fixture.invalid/api/openmem/v1', apiKey: 'fixture-key' });
    let creates = 0;
    service.cloud.call = async (endpoint, input) => {
      assert.equal(endpoint, 'create/space'); assert.deepEqual(input, { space_name: 'current-project' }); creates++;
      return { space_id: 'space' } as any;
    };
    if (complete) await appendFile(path, JSON.stringify({ type: 'message', id: 'answer', parentId: 'user',
      timestamp: new Date().toISOString(), message: { role: 'assistant', content: 'done', stopReason: 'stop' } }) + '\n');
    service.prime.readStatus = async () => [{ sessionId: 'native', sessionFile: path, cwd: root, isSessionActive: !complete,
      activity: complete ? 'idle' : 'busy', isStreaming: false, isCompacting: false, unfinishedActionCount: 0,
      sessionActions: { queuedCount: 0, steering: [], followUps: [] } }];
    await service.prime.flush();
    assert.equal(creates, 1);
    assert.deepEqual(service.store.memory.resolve('prime-agent', root)?.spaceIds, ['space']);
    const message = service.store.row("SELECT message FROM traces WHERE json_extract(message,'$.content')='ordinary conversation'");
    assert.equal(JSON.parse(String(message?.message)).chat_time, time);
    assert.equal(service.store.memory.resolve('prime-agent', join(home, 'history-only')), undefined);
    assert.equal(service.store.rows('SELECT * FROM auto_history_jobs').length, 1);
  });
}

// create-context-service
{
  async function fixture(t: TestContext) {
    const directory = mkdtempSync(join(tmpdir(), 'pm-create-context-'));
    let creationCount = 0;
    const services: ConfiguredPluginService[] = [], servers: ReturnType<typeof createLocalServer>[] = [];
    t.after(async () => {
      for (const server of servers) if (server.listening) await new Promise<void>(resolve => server.close(() => resolve()));
      for (const service of services) if (service.store.db.isOpen) service.close();
      rmSync(directory, { recursive: true, force: true });
    });
    async function start() {
      const service = new ConfiguredPluginService(directory, { home: directory, codexRoots: [] });
      configureAgent(directory, 'qwen-code');
      // These fixtures exercise explicit commands without automatic Space creation.
      t.mock.method(service['automaticSpace'], 'ensure', async () => {}); services.push(service);
      service.configure({ apiKey: 'fixture-key' });
      service.cloud.call = async <T>(endpoint: string) => {
        if (endpoint === 'create/space') return { space_id: 'space-' + ++creationCount } as T;
        assert.equal(endpoint, 'get/memory');
        return { topic_detail_list: [] } as T;
      };
      const server = createLocalServer(service); servers.push(server);
      server.listen(0, '127.0.0.1'); await once(server, 'listening');
      const address = server.address(); assert.ok(address && typeof address !== 'string');
      const post = async (path: string, body: unknown) => {
        const response = await fetch(`http://127.0.0.1:${address.port}/api/${path}`, {
          method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
        });
        return { status: response.status, body: await response.json() as any };
      };
      return { service, server, post };
    }
    return { ...await start(), start, creationCount: () => creationCount };
  }

  const identity = { agentType: 'qwen-code', nativeSessionId: 'native-main', cwd: '/work/dialog-project', event: 'turn-start', turnKey: 'input-1' };

  for (const parameters of [{}]) test(`concurrent and restarted retries ${Object.keys(parameters).length ? 'with explicit options' : 'without options'} return the original creation result without making another Space`, async t => {
    const { service, server, post, start, creationCount } = await fixture(t);
    const context = (await post('create-context', identity)).body.createContext;
    const input = { context, ...parameters };
    const [first, second] = await Promise.all([post('create', input), post('create', input)]);
    assert.equal(first.body.status, 'CREATED'); assert.deepEqual(second.body, first.body);
    await new Promise<void>(resolve => server.close(() => resolve())); service.close();
    const restarted = await start();
    assert.deepEqual((await restarted.post('create', input)).body, first.body);
    assert.equal(creationCount(), 1);
  });
}

// space-create-defaults
{
  async function listen(server: Server) {
    server.listen(0, '127.0.0.1'); await once(server, 'listening');
    const address = server.address(); assert.ok(address && typeof address !== 'string');
    return `http://127.0.0.1:${address.port}`;
  }

  async function fixture(t: TestContext) {
    const directory = mkdtempSync(join(tmpdir(), 'pm-space-defaults-'));
    const calls: { path: string; body: Record<string, unknown> }[] = [];
    const cloud = createServer(async (req, res) => {
      let raw = ''; for await (const chunk of req) raw += chunk;
      const path = req.url!;
      calls.push({ path, body: JSON.parse(raw || '{}') });
      const creating = path.endsWith('/create/space');
      res.setHeader('Content-Type', 'application/json');
      res.end(JSON.stringify({ code: 0,
        data: path.endsWith('/list/space') ? [{ space_id: 'existing' }] : creating ? { space_id: 'created-space' } : { topic_detail_list: [] } }));
    });
    const cloudUrl = await listen(cloud);
    const service = new ConfiguredPluginService(directory, { home: directory, codexRoots: [] });
      configureAgent(directory, 'qwen-code');
      // These fixtures exercise explicit commands without automatic Space creation.
      t.mock.method(service['automaticSpace'], 'ensure', async () => {});
    service.configure({ baseUrl: cloudUrl, apiKey: 'fixture-key' });
    const local = createLocalServer(service), localUrl = await listen(local);
    t.after(async () => {
      await new Promise<void>(resolve => local.close(() => resolve()));
      await service.stop();
      await new Promise<void>(resolve => cloud.close(() => resolve()));
      rmSync(directory, { recursive: true, force: true });
    });
    const post = async (path: string, input: unknown) => {
      const response = await fetch(localUrl + path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(input) });
      return await response.json() as any;
    };
    return { directory, service, calls, localUrl, post };
  }

  const projectRoot = '/work/项目 folder';

  test('explicit cloud rejection reports a retryable failure and leaves manual binding available', async t => {
    const f = await fixture(t);
    const { createContext: context } = await f.service.createContext({ agentType: 'qwen-code', nativeSessionId: 'native',
      cwd: projectRoot, event: 'turn-start', turnKey: 'first' });
    f.service.cloud.call = async () => { throw Object.assign(new Error('request rejected'), { uncertain: false }); };
    const failed = await f.post('/api/create', { context });
    assert.equal(failed.status, 'UNAVAILABLE');
    assert.match(failed.error.message, /creation failed.*Try again later/);
    assert.equal((await f.post('/api/bind-project', { context, spaceId: 'existing' })).status, 'BOUND');
  });

  test('legacy creation receipts with a domain are replayed without another cloud creation', async t => {
    const f = await fixture(t);
    const { createContext: context } = await f.service.createContext({ agentType: 'qwen-code', nativeSessionId: 'native',
      cwd: projectRoot, event: 'turn-start', turnKey: 'first' });
    const created = await f.post('/api/create', { context, name: 'Legacy name', domain: '编程' });
    assert.equal(created.status, 'CREATED');
    f.service.store.db.prepare('UPDATE create_contexts SET request=? WHERE token=?')
      .run(JSON.stringify({ name: 'Legacy name', domain: '编程' }), context);
    assert.deepEqual(await f.post('/api/create', { context, name: 'Legacy name' }), created);
    assert.equal((await f.post('/api/create', { context, name: 'Different name' })).status, 'CONTEXT_MISSING');
    assert.equal(f.calls.filter(call => call.path.includes('create')).length, 1);
  });
}
