import test from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { once } from 'node:events';
import { mkdtemp, rm } from 'node:fs/promises';
import { join } from 'node:path';
import { PluginService } from '../helpers/configured-service.ts';
import { createLocalServer } from '../../src/server/http.ts';
import { resolveMcpContext } from '../../src/mcp/context.ts';
import { personalMemory } from '../../src/server/personal.ts';
async function fixture(t: test.TestContext) {
    const home = await mkdtemp('/tmp/memos-eight-tools-');
    const calls: Array<{
        path: string;
        body: any;
    }> = [];
    let write = 0;
    let afterRead: (() => void) | undefined;
    let mode = '';
    const cloud = createServer(async (req, res) => {
        let content = '';
        for await (const chunk of req)
            content += chunk;
        const body = content ? JSON.parse(content) : {};
        calls.push({ path: req.url!, body });
        if (mode === 'denied-source' && req.url!.endsWith('/get/message')) {
            res.writeHead(403);
            res.end('{}');
            return;
        }
        if (mode === 'disconnect-write' && req.url!.endsWith('/add/message')) {
            req.socket.destroy();
            return;
        }
        if (mode === 'fail-status' && req.url!.endsWith('/get/status')) {
            res.writeHead(503);
            res.end('{}');
            return;
        }
        let data: any;
        if (req.url!.includes('/v1/get/memory/')) {
            const id = decodeURIComponent(req.url!.split('/').at(-1)!);
            data = { id, space_id: id.startsWith('b-') ? 'B' : 'A', content: id.startsWith('b-') ? 'PRIVATE B' : 'project detail', sources: [{ conversation_id: 'external-source' }] };
        }
        else if (req.url!.endsWith('/search/memory'))
            data = { memory_detail_list: [{ memory: 'PERSONAL SECRET' }], project_detail_list: { topics: [{ id: 'a-topic', space_id: 'A', content: 'project answer' }, { id: 'b-topic', space_id: 'B', content: 'PRIVATE B' }], decisions: [], experiences: [], timelines: [], episodes: [], messages: [] } };
        else if (req.url!.endsWith('/get/memory'))
            data = body.topic_id ? { total: 1, entry_detail_list: [{ id: 'a-memory', space_id: 'A', content: 'entry' }] } : { total: 1, topic_detail_list: [{ id: 'a-topic', space_id: body.space_id, content: 'topic' }] };
        else if (req.url!.endsWith('/get/message'))
            data = { messages: [{ id: 'a-source', space_id: 'A', role: 'user', content: 'original', chat_time: '2026-12-10T10:00:00.123Z' }, { id: 'b-source', space_id: 'B', content: 'PRIVATE B' }] };
        else if (req.url!.endsWith('/add/message'))
            data = { success: true, task_id: 'task-' + (++write) };
        else if (req.url!.endsWith('/get/status'))
            data = { task_id: body.task_id, status: 'completed' };
        else {
            res.writeHead(404);
            res.end('{}');
            return;
        }
        if (mode === 'unscoped-source' && req.url!.endsWith('/get/message'))
            data = { message_detail_list: [{ role: 'user', content: 'cloud-authorized original', chat_time: '2026-12-10T10:00:00.123Z' }] };
        if (mode === 'empty-source' && req.url!.endsWith('/get/message'))
            data = { message_detail_list: [] };
        if (mode === 'missing-source' && req.url!.endsWith('/get/message'))
            data = {};
        afterRead?.();
        afterRead = undefined;
        res.setHeader('content-type', 'application/json');
        res.end(JSON.stringify({ code: 0, data }));
    });
    cloud.listen(0, '127.0.0.1');
    await once(cloud, 'listening');
    const ca = cloud.address();
    assert.ok(ca && typeof ca !== 'string');
    let service = new PluginService(join(home, 'data'), { home, codexRoots: [] });
    service.configure({ apiKey: 'fixture', baseUrl: `http://127.0.0.1:${ca.port}/api/openmem/v1` });
    const { scopeId } = service.store.bindProject('project', home, 'A', service.config.value.baseUrl, 'qwen-code');
    const identity = { agentType: 'qwen-code', nativeSessionId: 'native', nativeTurnId: 'turn', cwd: home, event: 'turn-start' as const };
    const token = (await service.createContext(identity)).createContext;
    const session = service.store.registerSession(identity);
    service.store.startTurn(session.id, 'turn');
    let local = createLocalServer(service);
    local.listen(0, '127.0.0.1');
    await once(local, 'listening');
    const call = async (name: string, args: unknown = {}, context = token) => {
        const a = local.address();
        assert.ok(a && typeof a !== 'string');
        const res = await fetch(`http://127.0.0.1:${a.port}/api/mcp`, { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ name, arguments: args, context }) });
        return await res.json() as any;
    };
    t.after(async () => { await new Promise<void>(done => local.close(() => done())); await service.stop(); await new Promise<void>(done => cloud.close(() => done())); await rm(home, { recursive: true, force: true }); });
    return { mode(value: string) { mode = value; }, get service() { return service; }, calls, call, token, identity, home, scopeId, session,
        afterRead(fn: () => void) { afterRead = fn; },
        async restart() { await new Promise<void>(done => local.close(() => done())); await service.stop(); service = new PluginService(join(home, 'data'), { home, codexRoots: [] }); local = createLocalServer(service); local.listen(0, '127.0.0.1'); await once(local, 'listening'); },
    };
}
test('all eight tools reach existing cloud clients with scoped structured results and original source time', async (t) => {
    const f = await fixture(t);
    const search = await f.call('search_project_memory', { query: 'same question' });
    assert.equal(search.ok, true, JSON.stringify(search));
    assert.match(search.data.content, /project answer/);
    assert.doesNotMatch(JSON.stringify(search), /PRIVATE B|PERSONAL SECRET/);
    assert.deepEqual(f.calls.at(-1)!.body.space_ids, ['A']);
    assert.deepEqual(f.calls.at(-1)!.body.include_memory_view, ['project']);
    assert.equal((await f.call('list_topics', { space_id: 'A' })).data.topic_detail_list[0].id, 'a-topic');
    assert.equal((await f.call('list_memories', { topic_id: 'a-topic', type: 'decision' })).data.entry_detail_list[0].id, 'a-memory');
    assert.equal((await f.call('get_memory', { memory_id: 'a-memory' })).data.content, 'project detail');
    const source = await f.call('get_source_messages', { conversation_id: 'external-source' });
    assert.equal(source.data.messages.length, 2);
    assert.equal(source.data.messages[0].chat_time, '2026-12-10T10:00:00.123Z');
    const material = await f.call('add_materials', { messages: [{ role: 'user', content: 'raw evidence', chat_time: '2026-12-10T10:00:00.123Z' }] });
    assert.equal(material.status, 'ACCEPTED', JSON.stringify(material));
    assert.deepEqual(f.calls.at(-1)!.body.space_ids, ['A']);
    assert.equal(f.calls.at(-1)!.body.messages[0].chat_time, '2026-12-10T10:00:00.123Z');
    const conclusion = await f.call('add_conclusions', { conclusions: ['decision'], messages: [{ role: 'user', content: 'basis' }] });
    assert.equal(conclusion.status, 'ACCEPTED');
    assert.equal(conclusion.data.kind, 'conclusions');
    assert.match(f.calls.at(-1)!.body.messages.at(-1).content, /Conclusion\ndecision/);
    const task = material.data.deliveries[0].taskId;
    await f.restart();
    const status = await f.call('get_task_status', { task_id: task });
    assert.equal(status.data.status, 'completed', JSON.stringify(status));
    assert.equal(status.data.task_id, task);
});
test('equal project, session and turn names across Agents retain independent writes and receipts',async t=>{
 const f=await fixture(t);
 f.service.store.bindProject('project',f.home,'B',f.service.config.value.baseUrl,'claude-code');
 const other=(await f.service.createContext({...f.identity,agentType:'claude-code'})).createContext;
 assert.ok(other&&other!==f.token);
 const request=async(_path:string,body:any)=>f.service.bindContext(body);
 assert.equal(await resolveMcpContext({context:other},'qwen-code',{},request),'');
 assert.equal(await resolveMcpContext({context:f.token},'claude-code',{},request),'');
 const a=await f.call('add_materials',{messages:[{role:'user',content:'Qwen material'}]},f.token);
 assert.equal(a.status,'ACCEPTED');assert.deepEqual(f.calls.at(-1)!.body.space_ids,['A']);
 const b=await f.call('add_materials',{messages:[{role:'user',content:'Claude material'}]},other);
 assert.equal(b.status,'ACCEPTED');assert.deepEqual(f.calls.at(-1)!.body.space_ids,['B']);
 const count=f.calls.length;
 assert.equal((await f.call('get_task_status',{task_id:a.data.deliveries[0].taskId},other)).status,'OUT_OF_SCOPE');
 assert.equal((await f.call('get_task_status',{task_id:b.data.deliveries[0].taskId},f.token)).status,'OUT_OF_SCOPE');
 assert.equal(f.calls.length,count);
});
test('multiple targets without selection, missing binding and stale identities produce zero writes', async (t) => {
    const f = await fixture(t);
    f.service.store.bindProject('project', f.home, 'B', f.service.config.value.baseUrl, 'qwen-code');
    const before = f.calls.length;
    assert.equal((await f.call('add_materials', { messages: [{ role: 'user', content: 'text' }] })).status, 'TARGET_REQUIRED');
    assert.equal((await f.call('add_conclusions', { conclusions: ['text'] })).status, 'TARGET_REQUIRED');
    assert.equal((await f.call('add_materials', { messages: [{ role: 'user', content: 'text' }], space_id: 'C' })).status, 'OUT_OF_SCOPE');
    assert.equal(f.calls.length, before);
    const selected = await f.call('add_materials', { messages: [{ role: 'user', content: 'text' }], space_id: 'A' });
    assert.equal(selected.status, 'ACCEPTED');
    assert.deepEqual(f.calls.at(-1)!.body.space_ids, ['A']);
    await f.service.createContext({ ...f.identity, nativeTurnId: 'next' });
    const count = f.calls.length;
    assert.equal((await f.call('get_memory', { memory_id: 'a-memory' })).status, 'CONTEXT_MISSING');
    assert.equal(f.calls.length, count);
});
test('foreign IDs and receipt IDs are refused and binding changes during reads suppress results', async (t) => {
    const f = await fixture(t);
    const bad = await f.call('get_memory', { memory_id: 'b-memory' });
    assert.equal(bad.ok, false);
    assert.doesNotMatch(JSON.stringify(bad), /PRIVATE B/);
    assert.equal((await f.call('list_memories', { topic_id: 'b-topic', type: 'decision' })).ok, false);
    const before = f.calls.length;
    assert.equal((await f.call('get_task_status', { task_id: 'someone-else-task' })).status, 'OUT_OF_SCOPE');
    assert.equal(f.calls.length, before);
    f.afterRead(() => { f.service.store.db.prepare('UPDATE bindings SET boundAt=? WHERE objectId=?').run('2099-01-01T00:00:00Z', f.scopeId); });
    const stale = await f.call('list_topics', { space_id: 'A' });
    assert.equal(stale.ok, false);
    assert.doesNotMatch(JSON.stringify(stale), /a-topic/);
});
test('Server rejects CLI passthrough arguments and unbound project tools without cloud fallback', async (t) => {
    const f = await fixture(t);
    const before = f.calls.length;
    assert.equal((await f.call('memos', { args: ['delete', '--all'] })).status, 'INVALID_INPUT');
    assert.equal((await f.call('list_topics', { space_id: 'A', size: 51 })).status, 'INVALID_INPUT');
    f.service.store.db.prepare('DELETE FROM bindings WHERE objectId=?').run(f.scopeId);
    assert.equal((await f.call('search_project_memory', { query: 'q' })).status, 'NOT_BOUND');
    assert.equal(f.calls.length, before);
});
test('an interrupted write is uncertain, persisted and sent only once', async (t) => {
    const f = await fixture(t);
    f.mode('disconnect-write');
    const result = await f.call('add_materials', { messages: [{ role: 'user', content: 'material' }] });
    assert.equal(result.status, 'UNCERTAIN', JSON.stringify(result));
    assert.equal(f.calls.filter(row => row.path.endsWith('/add/message')).length, 1);
    assert.equal(f.service.store.row('SELECT status FROM mcp_submissions')?.status, 'uncertain');
    await f.restart();
    assert.equal(f.calls.filter(row => row.path.endsWith('/add/message')).length, 1);
});
test('source messages use cloud authorization and accept message_detail_list without Space fields', async (t) => {
    const f = await fixture(t);
    f.mode('unscoped-source');
    const result = await f.call('get_source_messages', { conversation_id: f.session.id });
    assert.equal(result.status, 'OK', JSON.stringify(result));
    const cli = await personalMemory(f.service, { command: 'messages', input: { conversation_id: f.session.id, message_limit_number: 20 }, context: f.token });
    assert.equal(cli.ok, true);
    assert.deepEqual(result.data.messages, (cli.data as any).data.message_detail_list);
    assert.equal(result.data.messages[0].chat_time, '2026-12-10T10:00:00.123Z');
    assert.deepEqual(f.calls.at(-1)!.body, { conversation_id: f.session.id, message_limit_number: 20, user_id: 'memos-cli' });
});
test('explicit source IDs from another local project reach the cloud without local ownership checks', async t => {
    const f = await fixture(t);
    const cwd = join(f.home, 'other');
    f.service.store.bindProject('other', cwd, 'B', f.service.config.value.baseUrl, 'qwen-code');
    const source = f.service.store.registerSession({ agentType: 'qwen-code', nativeSessionId: 'other-native', cwd });
    const turn = f.service.store.startTurn(source.id, 'other-turn');
    for (const conversation_id of [source.id, turn.id, 'qwen-code:other-native']) {
        const result = await f.call('get_source_messages', { conversation_id, limit: 1 });
        assert.equal(result.status, 'OK', JSON.stringify(result));
        assert.equal(result.data.messages.length, 1);
        assert.deepEqual(f.calls.at(-1)!.body, { conversation_id, message_limit_number: 1, user_id: 'memos-cli' });
    }
});
test('source retrieval does not require local bindings and returns cloud-authorized rows from other Spaces', async t => {
    const f = await fixture(t);
    f.service.store.db.prepare('DELETE FROM bindings WHERE objectId=?').run(f.scopeId);
    const result = await f.call('get_source_messages', { conversation_id: 'external-source' });
    assert.equal(result.status, 'OK', JSON.stringify(result));
    assert.deepEqual(result.data.messages.map((row: any) => row.space_id), ['A', 'B']);
});
test('empty source lists succeed while malformed responses and cloud denial remain failures', async t => {
    const f = await fixture(t);
    f.mode('empty-source');
    const empty = await f.call('get_source_messages', { conversation_id: 'empty-source' });
    assert.equal(empty.status, 'OK', JSON.stringify(empty));
    assert.deepEqual(empty.data.messages, []);
    for (const mode of ['missing-source', 'denied-source']) {
        f.mode(mode);
        const result = await f.call('get_source_messages', { conversation_id: 'external-source' });
        assert.equal(result.status, 'UNAVAILABLE', JSON.stringify(result));
        assert.equal(result.data, null);
    }
});
test('source reads retain current-turn and connection validation without depending on bindings', async t => {
    const f = await fixture(t);
    f.afterRead(() => { f.service.store.db.prepare('DELETE FROM bindings WHERE objectId=?').run(f.scopeId); });
    assert.equal((await f.call('get_source_messages', { conversation_id: 'external-source' })).status, 'OK');
    f.afterRead(() => { f.service.configure({ apiKey: 'changed-fixture' }); });
    const changed = await f.call('get_source_messages', { conversation_id: 'external-source' });
    assert.equal(changed.ok, false);
    assert.equal(changed.data, null);
    await f.service.createContext({ ...f.identity, nativeTurnId: 'next' });
    const before = f.calls.length;
    assert.equal((await f.call('get_source_messages', { conversation_id: 'external-source' })).status, 'CONTEXT_MISSING');
    assert.equal(f.calls.length, before);
});
test('a turn change during a source read suppresses the completed cloud response', async t => {
    const f = await fixture(t);
    const execute = f.service.personal.execute.bind(f.service.personal);
    t.mock.method(f.service.personal, 'execute', async (...args: Parameters<typeof execute>) => {
        const result = await execute(...args);
        await f.service.createContext({ ...f.identity, nativeTurnId: 'next' });
        return result;
    });
    const result = await f.call('get_source_messages', { conversation_id: 'external-source' });
    assert.equal(result.status, 'CONTEXT_MISSING');
    assert.equal(result.data, null);
    assert.equal(f.calls.filter(row => row.path.endsWith('/get/message')).length, 1);
});
test('accepted task remains accepted when its processing state is unknown', async (t) => {
    const f = await fixture(t);
    const upload = await f.call('add_conclusions', { conclusions: ['decision'] });
    f.mode('fail-status');
    const result = await f.call('get_task_status', { task_id: upload.data.deliveries[0].taskId });
    assert.equal(result.status, 'UNKNOWN');
    assert.equal(result.data.accepted, true);
    assert.equal(result.data.status, 'unknown');
    assert.equal(f.calls.filter(row => row.path.endsWith('/add/message')).length, 1);
});

test('rebinding during shared add validation cannot grant an in-flight MCP write a new binding generation',async t=>{
 const f=await fixture(t);
 const resolve=f.service.projectContext.bind(f.service);let calls=0;
 t.mock.method(f.service,'projectContext',async(token:unknown)=>{
  const identity=await resolve(token);
  if(++calls===4)f.service.store.db.prepare('UPDATE bindings SET boundAt=? WHERE objectId=?').run('2099-01-01T00:00:00Z',f.scopeId);
  return identity;
 });
 const result=await f.call('add_materials',{messages:[{role:'user',content:'material'}]});
 assert.equal(result.ok,false);assert.equal(f.calls.filter(call=>call.path.endsWith('/add/message')).length,0);
});
