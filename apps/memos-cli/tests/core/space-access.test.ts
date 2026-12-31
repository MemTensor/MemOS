import { executeMcpTool } from '../../src/mcp/service.ts';
import { test, type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { codexProject, PluginService } from '../helpers/configured-service.ts';
import { memoryPage } from '../../src/server/memory-browser.ts';
import { readSourceMessages } from '../../src/server/personal.ts';
import { addMemory } from '../../src/server/add.ts';
import { completeSpaceList } from '../../src/server/space-access.ts';

const snapshot = (...ids: string[]) => ({
    ok: true, status: 'SUCCESS', error: null,
    data: { code: 0, data: { list: ids.map(space_id => ({ space_id, space_name: 'Name ' + space_id })) } },
});

function fixture(t: TestContext) {
    const home = mkdtempSync(join(tmpdir(), 'pm-access-'));
    const service = new PluginService(join(home, 'data'), { home, codexRoots: [] });
    t.after(async () => { await service.stop(); rmSync(home, { recursive: true, force: true }); });
    service.configure({ apiKey: 'first' });
    const { store, spaceAccess: access } = service;
    let ids = ['A', 'B'], calls = 0;
    service.personal.execute = async command => {
        assert.equal(command, 'space list'); calls++;
        return snapshot(...ids);
    };
    service.cloud.call = async <T>() => ({ topic_detail_list: [], total: 0 } as T);
    const bind = (id: string, root = '/access', agent = 'qwen-code') =>
        store.bindProject('Project', root, id, service.config.value.baseUrl, agent).scopeId;
    return { service, store, access, bind, set: (...next: string[]) => { ids = next; }, calls: () => calls };
}

test('server start, session openings, manual refresh and connection changes use scoped five-minute checks', async t => {
    t.mock.timers.enable({ apis: ['Date'], now: Date.now() });
    const f = fixture(t);
    const scope = f.bind('A');
    f.service.start();
    await f.access.inFlight;
    assert.equal(f.calls(), 1);
    const open = (nativeSessionId: string) => f.service.event({ agentType: 'qwen-code', cwd: '/access', nativeSessionId, event: 'session-start' });
    t.mock.timers.tick(299999);
    await open('one');
    await f.service.bind(scope, 'B');
    assert.equal(f.calls(), 1);
    t.mock.timers.tick(1);
    await Promise.all([open('two'), open('three')]);
    assert.equal(f.calls(), 2);
    await f.service.listSpaces({ scope: 'account' });
    assert.equal(f.calls(), 3);
    f.set();
    f.service.configure({ apiKey: 'second' });
    await f.access.inFlight;
    f.service.configure({ baseUrl: 'https://other.invalid' });
    await f.access.inFlight;
    assert.equal(f.calls(), 5);
    assert.deepEqual(f.store.binding(scope)?.spaceIds.sort(), ['A','B']);
    await assert.rejects(f.access.require('A'), /not accessible/);
});

test('revocation unbinds every project and Agent on this connection, preserves A and requires a new manual bind after restoration', async t => {
    const f = fixture(t);
    const first = f.bind('A');
    await f.service.bind(first, 'B');
    const second = f.bind('B', '/two', 'deepseek-harness');
    const native = codexProject(f.store, '/access', []);
    const third = f.store.bindProject(native.name, native.root, 'B', f.service.config.value.baseUrl, 'codex-cli', '', false, native).scopeId;
    const time = f.store.row("SELECT boundAt FROM bindings WHERE objectId=? AND spaceId='A'", first)!.boundAt;
    assert.ok(f.store.row("SELECT 1 FROM auto_history_jobs WHERE spaceId='B'"));
    f.set('A');
    assert.ok((await f.access.refresh()).ok);
    assert.deepEqual(f.store.binding(first)?.spaceIds, ['A']);
    assert.equal(f.store.row("SELECT boundAt FROM bindings WHERE objectId=? AND spaceId='A'", first)?.boundAt, time);
    for (const scope of [second, third]) assert.equal(f.store.binding(scope)?.status, 'unbound');
    assert.equal(f.store.row("SELECT 1 FROM project_overviews WHERE spaceId='B'"), undefined);
    assert.equal(f.store.row("SELECT 1 FROM auto_history_jobs WHERE spaceId='B'"), undefined);
    assert.ok(f.access.denied('B'));
    const row = f.store.row("SELECT * FROM space_names WHERE spaceId='B'")!;
    assert.ok(row.deniedAt && row.checkedAt && row.lastErrorCode);
    await assert.rejects(f.service.bind(first, 'B'), /not accessible/);
    await assert.rejects(f.service.bindProject({ root: '/new', agentType: 'qwen-code', spaceId: 'B' }), /not accessible/);
    assert.throws(() => f.bind('B', '/third'), /revoked/);
    f.set('A','B'); await f.access.refresh();
    assert.equal(f.store.binding(second)?.status, 'unbound');
    await f.service.bind(first, 'B');
    assert.deepEqual(f.store.binding(first)?.spaceIds.sort(), ['A','B']);
    assert.equal(f.store.binding(second)?.status, 'unbound');
});

test('incomplete responses, failed authorization and expired cache never trigger destructive cleanup', async t => {
    t.mock.timers.enable({ apis: ['Date'], now: Date.now() });
    const f = fixture(t), scope = f.bind('B');
    await f.access.check();
    const checked = f.access.checkedAt;
    t.mock.timers.tick(300000);
    for (const data of [{ list: [], total: 1 }, { list: [], pagination: { hasMore: true } },
        { list: [], next_cursor: 'two' }, { list: [], complete: false }, { list: [{}] },
        { list: [{space_id: 'A'}, {space_id: 'A'}] }, { spaces: [] }]) {
        assert.equal(completeSpaceList({ code: 0, data }), undefined);
    }
    f.service.personal.execute = async () => ({ ...snapshot(), data: { code: 0, data: { list: [], total: 2 } } });
    assert.equal(await f.access.check(), false);
    f.service.personal.execute = async () => ({ ok:false, status:'UNAVAILABLE', data:null, error:{ message:'HTTP 403' } });
    await assert.rejects(f.access.require('B'), /could not be verified/);
    assert.equal(f.access.checkedAt, checked);
    assert.deepEqual(f.store.binding(scope)?.spaceIds, ['B']);
    assert.equal(f.access.denied('B'), false);
});

test('stale account response cannot cross a connection change or revoke a concurrently created Space', async t => {
    const f = fixture(t);
    const old = f.bind('B');
    let finish!: (result: ReturnType<typeof snapshot>) => void;
    f.service.personal.execute = () => new Promise(resolve => { finish = resolve; });
    const first = f.access.refresh(); await Promise.resolve();
    f.service.configure({ apiKey:'other' });
    const next = f.bind('B', '/other');
    finish(snapshot());
    assert.equal((await first).ok, false);
    const current = f.access.refresh(); await Promise.resolve();
    f.access.created('new', 'Created');
    const fresh = f.bind('new', '/fresh');
    finish(snapshot());
    assert.ok((await current).ok);
    assert.deepEqual(f.store.binding(old)?.spaceIds, ['B']);
    assert.deepEqual(f.store.binding(fresh)?.spaceIds, ['new']);
    assert.equal(f.store.binding(next)?.status, 'unbound');
    assert.ok(f.access.allowed('new'));
});

test('a failed unbind rolls back authorization metadata, history and all projects together', async t => {
    const f = fixture(t), first = f.bind('B'), second = f.bind('B','/other');
    await f.access.check();
    f.store.db.exec("CREATE TRIGGER fail_unbind BEFORE DELETE ON bindings WHEN OLD.spaceId='B' BEGIN SELECT RAISE(ABORT,'fixture failure'); END");
    f.set();
    const before = f.access.revision;
    assert.equal((await f.access.refresh()).ok, false);
    assert.equal(f.access.allowed('B'), false);
    for (const id of [first,second]) assert.deepEqual(f.store.binding(id)?.spaceIds, ['B']);
    assert.equal(f.access.denied('B'), false);
    assert.ok(f.access.revision > before, 'notify readers of the temporary hold even when the transaction rolls back');
});

test('last target revoked blocks personal fallback and old-session creation, next session starts without historical backfill', async t => {
    const f = fixture(t), scope = f.bind('B');
    const turn = { agentType:'qwen-code', nativeSessionId:'old', cwd:'/access', event:'turn-start', turnKey:'one' };
    const { createContext } = await f.service.createContext(turn);
    assert.ok(createContext);
    f.set(); await f.access.refresh();
    assert.equal((await addMemory(f.service, { context:createContext, text:'private' })).status, 'NOT_BOUND');
    let creates = 0;
    f.service.cloud.call = async <T>(path: string) => {
        assert.equal(path,'create/space'); creates++;
        return { space_id:'new' } as T;
    };
    await f.service.createContext({ ...turn, turnKey:'two' });
    assert.equal(creates,0);
    const old = f.store.row("SELECT token FROM create_contexts WHERE current=1")!.token;
    await f.service.createContext({ ...turn, nativeSessionId:'new' });
    assert.equal((await f.service.add({ context:old, text:'must stay local' })).status, 'NOT_BOUND');
    assert.equal(await f.service.activation(turn), true, 'revocation preserves local capture');
    assert.equal(f.store.revokedSession(turn.agentType,turn.nativeSessionId),true);
    assert.equal(creates,1);
    assert.deepEqual(f.store.binding(scope)?.spaceIds,['new']);
    assert.equal(f.store.row('SELECT 1 FROM auto_history_jobs WHERE scopeId=?',scope), undefined);
    assert.equal(f.store.revokedProject(turn.agentType,turn.cwd), false);
});

test('a new Agent cannot backfill a peer’s revoked history when binding the same directory', async t => {
    const f = fixture(t);
    const prior = f.bind('B');
    f.set('A');
    await f.access.refresh();
    assert.equal(f.store.revokedProject('qwen-code','/access'),true);
    const next = await f.service.bindProject({root:'/access',agentType:'cursor-cli',spaceId:'A'});
    assert.deepEqual(f.store.binding(prior)?.spaceIds,['A']);
    assert.deepEqual(f.store.rows('SELECT scopeId FROM auto_history_jobs').map(row=>row.scopeId),[next.scopeId]);
});

test('Viewer discards in-flight Topic reads and blocks direct reads after revocation', async t => {
    const f = fixture(t);
    f.bind('B'); await f.access.check();
    let finish!: () => void, reads = 0;
    f.service.cloud.call = async <T>() => {
        reads++;
        await new Promise<void>(resolve => { finish = resolve; });
        return { total:1, topic_detail_list:[{ id:'old' }] } as T;
    };
    const params = new URLSearchParams({ space_id:'B' });
    const pending = memoryPage(f.service, params, 'topics');
    f.set('A'); await f.access.refresh(); finish();
    await assert.rejects(pending, /access changed/);
    await assert.rejects(memoryPage(f.service, params, 'topics'), /revoked/);
    await assert.rejects(memoryPage(f.service, new URLSearchParams({ space_id:'B', topic_id:'old', type:'decision' }), 'entries'), /revoked/);
    assert.equal(reads,1);
});

test('upgrading name-only metadata preserves names and bindings, then persists denial across subsequent restarts', async t => {
    const home = mkdtempSync(join(tmpdir(), 'pm-access-upgrade-'));
    const open = () => new PluginService(join(home, 'data'), { home, codexRoots: [] });
    let service = open();
    t.after(async () => { await service.stop(); rmSync(home, { recursive:true, force:true }); });
    service.configure({apiKey:'legacy'});
    const { scopeId } = service.store.bindProject('Project', '/legacy', 'B', service.config.value.baseUrl, 'qwen-code');
    service.store.cacheSpaceNames(new Map([['B','Legacy']]));
    service.store.creation.observe({agentType:'qwen-code', nativeSessionId:'old', cwd:'/legacy', event:'session-start'});
    for (const column of ['accessStatus','checkedAt','deniedAt','lastErrorCode'])
        service.store.db.exec('ALTER TABLE space_names DROP COLUMN ' + column);
    service.store.db.exec('ALTER TABLE project_agents DROP COLUMN revokedConnection');
    await service.stop();
    service = open();
    assert.equal(service.store.row("SELECT accessStatus FROM space_names WHERE spaceId='B'")?.accessStatus, 'unknown');
    assert.deepEqual(service.store.spaces(scopeId), [{spaceId:'B',name:'Legacy'}]);
    service.personal.execute = async () => snapshot();
    service.start(); await service.spaceAccess.inFlight;
    assert.equal(service.store.binding(scopeId)?.status,'unbound');
    await service.stop();
    service = open();
    assert.equal(service.spaceAccess.denied('B'),true);
    assert.equal(service.store.revokedProject('qwen-code','/legacy'),true);
    assert.equal(service.store.revokedSession('qwen-code','old'),true);
    assert.equal(service.store.binding(scopeId)?.status,'unbound');
    assert.equal(service.store.row("SELECT name FROM space_names WHERE spaceId='B'")?.name,'Legacy');
});

test('source and Topic detail reads discard denied Space content even when the caller supplied only an opaque ID', async t => {
    const f = fixture(t);
    f.bind('B');
    f.set('A');
    await f.access.refresh();
    const rows = [{ space_id:'B', content:'revoked' }];
    f.service.personal.execute = async () => ({ ok:true, status:'SUCCESS', error:null, data:{ data:{ messages:rows } } });
    const result = await readSourceMessages(f.service, { conversation_id:'opaque' });
    assert.equal(result.status,'NOT_BOUND');
    assert.equal(result.data,null);
    f.service.cloud.call = async <T>() => ({ total:1, entry_detail_list:rows } as T);
    const params = new URLSearchParams({ topic_id:'opaque', type:'decision' });
    await assert.rejects(memoryPage(f.service, params, 'entries'), /access changed/);
});

const oldTurn = { agentType: 'qwen-code', nativeSessionId: 'old', cwd: '/access', event: 'turn-start', turnKey: 'one' };

test('an old host turn cannot follow a key change into personal memory or follow a new binding', async t => {
    const f = fixture(t);
    f.bind('B');
    const { createContext: context } = await f.service.createContext(oldTurn);
    f.set('A'); await f.access.refresh();
    const sent: string[] = [];
    f.service.personal.execute = async command => { sent.push(command); return snapshot('A'); };
    f.service.cloud.call = async <T>(path: string) => { sent.push(path); return { task_id:'receipt' } as T; };
    f.service.configure({ apiKey:'second' });
    await f.service.createContext({ ...oldTurn, turnKey:'two' });
    const current = f.store.row("SELECT token FROM create_contexts WHERE current=1")!.token;
    assert.equal((await addMemory(f.service, { context:current, text:'private' })).status,'NOT_BOUND');
    f.service.configure({ apiKey:'first' });
    f.bind('C');
    assert.equal((await addMemory(f.service, { context:current, text:'private' })).status,'NOT_BOUND');
    assert.equal((await addMemory(f.service, { context, text:'private' })).status,'CONTEXT_MISSING');
    assert.deepEqual(sent, []);
});

test('CLI and MCP wait for a pending check and never dispatch to the revoked target', async t => {
    const f = fixture(t);
    f.bind('B');
    const {createContext:context, mcpContext} = await f.service.createContext(oldTurn);
    const calls: string[] = [];
    let finish!: (result:ReturnType<typeof snapshot>) => void;
    f.service.personal.execute = async () => new Promise(resolve => {finish=resolve;});
    f.service.cloud.call = async <T>(path:string) => { calls.push(path); return {task_id:'wrong'} as T; };
    f.service.cloud.callRaw = async <T>(path:string) => { calls.push(path); return {project_detail_list:{}} as T; };
    const pending = f.access.refresh();
    const write = f.service.add({context,text:'private'});
    const search = executeMcpTool(f.service,{context:mcpContext,name:'search_project_memory',arguments:{query:'private'}});
    await new Promise(resolve => setImmediate(resolve));
    finish(snapshot('A'));
    await pending;
    assert.equal((await write).status,'NOT_BOUND');
    assert.equal((await search).status,'NOT_BOUND');
    assert.deepEqual(calls,[]);
});

test('a local rollback pauses denied destinations only and successful resync releases the hold', async t => {
    const f = fixture(t);
    f.bind('B'); f.bind('A','/another');
    const {createContext:context} = await f.service.createContext(oldTurn);
    await f.access.check();
    f.store.db.exec("CREATE TRIGGER broken BEFORE DELETE ON bindings BEGIN SELECT RAISE(ABORT,'fixture'); END");
    f.set('A');
    assert.equal((await f.access.refresh()).ok, false);
    const calls:string[]=[];
    f.service.cloud.call = async <T>(path: string) => {
        calls.push(path);
        return (path === 'get/memory' ? { total: 0, topic_detail_list: [] } : { task_id: 'wrong' }) as T;
    };
    assert.equal((await f.service.add({context,text:'private'})).ok,false);
    assert.deepEqual(calls,[]);
    await memoryPage(f.service,new URLSearchParams({space_id:'A'}),'topics');
    assert.deepEqual(calls,['get/memory']);
    f.store.db.exec('DROP TRIGGER broken');
    f.set('A','B'); assert.equal((await f.access.refresh()).ok,true);
    assert.equal((await f.service.add({context,text:'allowed'})).status,'ACCEPTED');
});

test('revocation clears a saved creation receipt before automatic recovery can loop', async t => {
    const f = fixture(t);
    const scope = f.store.memory.ensure(f.store.createProject('example','/access').id,oldTurn.agentType);
    f.store.setCreating(scope,f.service.config.value.baseUrl);
    f.access.created('pending','Pending');
    f.store.db.prepare("UPDATE bindings SET pendingSpaceId='pending',status='unbound' WHERE objectId=?").run(scope);
    await f.access.refresh();
    assert.equal(f.store.row('SELECT pendingSpaceId FROM bindings WHERE objectId=?',scope)?.pendingSpaceId,null);
    assert.ok(f.access.denied('pending'));
});

test('an unrelated revocation leaves a scoped read intact, including a delayed response', async t => {
    const f = fixture(t);
    f.bind('A'); f.bind('B','/other'); await f.access.check();
    let finish!: () => void;
    f.service.cloud.call = async <T>() => {
        await new Promise<void>(resolve => {finish=resolve;});
        return {total:1,topic_detail_list:[{id:'topic-a',space_id:'A'}]} as T;
    };
    const read = memoryPage(f.service,new URLSearchParams({space_id:'A'}),'topics');
    f.set('A'); await f.access.refresh(); finish();
    assert.equal((await read).total,1);
});

test('explicit denial in a complete response takes precedence over presence in the list', async t => {
    const f = fixture(t);
    const scope = f.bind('B');
    f.service.personal.execute = async () => ({...snapshot(),data:{code:0,data:{list:[
        {space_id:'A',access_status:'accessible'}, {space_id:'B',access_status:'denied'}]}}});
    assert.ok((await f.access.refresh()).ok);
    assert.deepEqual(f.store.binding(scope)?.spaceIds,[]);
    assert.equal(f.access.denied('B'),true);
    assert.equal(f.access.allowed('A'),true);
});

test('a connection switch hides foreign Space IDs while preserving the old binding for its owner', async t => {
    const f = fixture(t), id = f.bind('B');
    const {createContext:context} = await f.service.createContext(oldTurn);
    f.service.configure({apiKey:'other-key'});
    f.set('A'); await f.access.refresh();
    assert.equal(f.service.bindingState().some(row => row.id === id),false);
    assert.deepEqual(f.service.projectSpaces(id),[]);
    assert.equal((await f.service.projectSpacesDialog({context})).status,'EMPTY');
    assert.equal((await f.service.unbindDialog({context,spaceId:'B'})).status,'NOT_BOUND');
    assert.throws(() => f.service.unbind(id,'B'), /original cloud connection/);
    assert.deepEqual(f.store.binding(id)?.spaceIds,['B']);
    f.service.configure({apiKey:'first'});
    assert.equal(f.service.projectSpaces(id)[0]?.spaceId,'B');
});

test('an expired check that fails retains bindings, pauses writes and recovers on manual refresh', async t => {
    t.mock.timers.enable({apis:['Date'],now:Date.now()});
    const f = fixture(t), id = f.bind('B');
    const {createContext:context} = await f.service.createContext(oldTurn);
    await f.access.refresh();
    t.mock.timers.tick(300001);
    const execute = f.service.personal.execute;
    f.service.personal.execute = async () => { throw new Error('offline'); };
    let sends = 0;
    f.service.cloud.call = async <T>() => { sends++; return {task_id:'receipt'} as T; };
    assert.equal(await f.access.check(),false);
    assert.equal((await f.service.add({context,text:'hold'})).ok,false);
    assert.deepEqual(f.store.binding(id)?.spaceIds,['B']);
    assert.equal(sends,0);
    f.service.personal.execute=execute;
    await f.service.listSpaces({scope:'account'});
    assert.equal((await f.service.add({context,text:'send'})).ok,true);
    assert.equal(sends,1);
});
