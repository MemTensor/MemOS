import { test, type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { once } from 'node:events';
import { mkdtempSync, rmSync, writeFileSync, readFileSync, existsSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { PluginService } from '../../src/server/service.ts';
import { createLocalServer } from '../../src/server/http.ts';
import { Configuration, connectionIdentity } from '../../src/config/config.ts';
import { Store } from '../../src/storage/store.ts';
import { personalSearchContent } from '../../src/server/personal.ts';

async function fixture(t: TestContext) {
    const directory = mkdtempSync(join(tmpdir(), 'pm-personal-server-'));
    const calls: { path: string; body: Record<string, any>; authorization?: string }[] = [];
    const cloud = createServer(async (req, res) => {
        const chunks = [];
        for await (const chunk of req) chunks.push(chunk);
        const body = JSON.parse(Buffer.concat(chunks).toString() || '{}');
        calls.push({ path: req.url!, body, authorization: req.headers.authorization });
        res.setHeader('Content-Type', 'application/json');
        res.end(JSON.stringify({ code: 0, data: req.url?.endsWith('/add/message')
            ? { success: true, task_id: 'personal-task' } : { memory_detail_list: [{ id: 'memory', memory: 'personal fact', metadata: { private: 'hidden' }, sources: [{ id: 'source' }] }] } }));
    });
    cloud.listen(0, '127.0.0.1'); await once(cloud, 'listening');
    const address = cloud.address(); assert.ok(address && typeof address !== 'string');
    const service = new PluginService(directory, { home: directory, codexRoots: [] });
    service.configure({ apiKey: 'fixture-key', personalBaseUrl: `http://127.0.0.1:${address.port}/api/openmem/v1`, baseUrl: 'http://127.0.0.1:1/project' });
    const local = createLocalServer(service); local.listen(0, '127.0.0.1'); await once(local, 'listening');
    const localAddress = local.address(); assert.ok(localAddress && typeof localAddress !== 'string');
    t.after(async () => {
        await new Promise<void>(resolve => local.close(() => resolve()));
        await service.stop();
        await new Promise<void>(resolve => cloud.close(() => resolve()));
        rmSync(directory, { recursive: true, force: true });
    });
    const post = async (path: string, body: unknown) => {
        const response = await fetch(`http://127.0.0.1:${localAddress.port}${path}`, { method: 'POST',
            headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
        return await response.json() as any;
    };
    return { service, calls, post, directory };
}

test('personal commands travel through local server with independent URL, response and shared Key', async t => {
    const f = await fixture(t);
    const result = await f.post('/api/personal-memory', { command: 'list', input: { page: 2, size: 3 } });
    assert.equal(result.ok, true, JSON.stringify(result));
    assert.equal(f.calls[0]?.path, '/api/openmem/v1/get/memory');
    assert.equal(f.calls[0]?.authorization, 'Token fixture-key');
    assert.deepEqual(f.calls[0]?.body, { user_id: 'memos-cli', page: 2, size: 3 });
    assert.equal(result.data.data.memory_detail_list[0].memory, 'personal fact');
});

test('unbound host search and add use personal memory while stale contexts and explicit Spaces never fall back', async t => {
    const f = await fixture(t);
    const identity = { agentType: 'qwen-code', nativeSessionId: 'host-session', cwd: f.directory, event: 'turn-start', turnKey: 'one' };
    const { createContext: context } = await f.service.createContext(identity);
    const search = await f.post('/api/search', { context, query: 'fact' });
    assert.equal(search.ok, true, JSON.stringify(search));
    assert.deepEqual(search.data, { content: 'personal fact' });
    const add = await f.post('/api/add', { context, text: 'remember' });
    assert.equal(add.ok, true, JSON.stringify(add));
    assert.equal(add.data.taskId, 'personal-task');
    for (const { body } of f.calls) {
        assert.equal(body.user_id, 'memos-cli');
        assert.equal(body.conversation_id, 'qwen-code:host-session');
        assert.equal('space_ids' in body, false);
        assert.equal('allow_memory_view' in body, false);
    }
    const count = f.calls.length;
    assert.equal((await f.post('/api/add', { context, text: 'bad', spaceId: 'unbound' })).ok, false);
    await f.service.createContext({ ...identity, turnKey: 'two' });
    assert.equal((await f.post('/api/search', { context, query: 'stale' })).status, 'CONTEXT_MISSING');
    assert.equal(f.calls.length, count);
});

test('a bound project cannot silently use personal list and a connection failure does not become personal search', async t => {
    const f = await fixture(t);
    f.service.store.bindProject('Project', f.directory, 'space', f.service.config.value.baseUrl, 'qwen-code');
    const { createContext: context } = await f.service.createContext({ agentType: 'qwen-code', nativeSessionId: 'bound', cwd: f.directory, event: 'turn-start', turnKey: 'one' });
    assert.equal((await f.post('/api/personal-memory', { command: 'list', input: {}, context })).status, 'PROJECT_PENDING');
    await f.post('/api/search', { context, query: 'project' });
    assert.deepEqual(f.calls, []);
});

test('admin exposes cloud CLI keys without credentials and changing personal URL leaves project binding active', async t => {
    const f = await fixture(t);
    const { scopeId } = f.service.store.bindProject('Project', f.directory, 'space', f.service.config.value.baseUrl, 'qwen-code');
    const connection = f.service.store.binding(scopeId)!.connectionId;
    const set = await f.post('/api/admin', { command: 'config set', input: { key: 'platform.base_url', value: 'http://localhost/new-personal' } });
    assert.equal(set.ok, true, JSON.stringify(set));
    assert.equal(f.service.config.value.personalBaseUrl, 'http://localhost/new-personal');
    assert.equal(f.service.store.binding(scopeId)!.connectionId, connection);
    assert.ok(f.service.store.memory.get(scopeId)?.enabledAt);
    const key = await f.post('/api/admin', { command: 'config get', input: { key: 'platform.api_key' } });
    assert.equal(key.ok, true);
    assert.equal(JSON.stringify(key).includes('fixture-key'), false);
    const user = await f.post('/api/admin', { command: 'config get', input: { key: 'defaults.user_id' } });
    assert.equal(user.data.value, 'memos-cli');
    assert.equal((await f.post('/api/admin', { command: 'config set', input: { key: 'defaults.user_id', value: 'other' } })).ok, false);
});

test('fixed user upgrade preserves same-account bindings and restartability without acquiring other connections', async t => {
    const directory = mkdtempSync(join(tmpdir(), 'pm-user-upgrade-'));
    t.after(() => rmSync(directory, { recursive: true, force: true }));
    const config = new Configuration(directory, { env: {}, home: directory });
    config.update({ apiKey: 'fixture-key', baseUrl: 'http://localhost/project' });
    config.value.userId = 'legacy-user';
    const oldIdentity = connectionIdentity(config.value);
    const store = new Store(join(directory, 'memory.sqlite'), config, directory);
    const { scopeId } = store.bindProject('Legacy', directory, 'space', config.value.baseUrl, 'qwen-code');
    assert.equal(store.binding(scopeId)!.connectionId, oldIdentity);
    store.close();
    writeFileSync(config.path, JSON.stringify(config.value));
    const service = new PluginService(directory, { home: directory, codexRoots: [] });
    assert.equal(service.config.value.userId, 'memos-cli');
    assert.equal(service.store.binding(scopeId)!.connectionId, connectionIdentity(service.config.value));
    assert.ok(service.store.memory.get(scopeId)?.enabledAt);
    assert.equal(JSON.parse(readFileSync(config.path, 'utf8')).identityMigration, undefined);
    assert.ok(existsSync(join(directory, 'memory.sqlite.before-memos-cli-user.sqlite')));
    await service.stop();
    const reloaded = new PluginService(directory, { home: directory, codexRoots: [] });
    assert.equal(reloaded.store.binding(scopeId)!.connectionId, connectionIdentity(reloaded.config.value));
    await reloaded.stop();
});

test('personal search exposes only body text across supported response envelopes', () => {
    const entries = [
        { memory_id: 'hidden-id', memory: 'fact', sources: [{ conversation_id: 'hidden-source' }] },
        { content: 'current body', metadata: { private: 'hidden-metadata' } },
        { content: '  ', memory: 'legacy body' },
        { text: 'text body' },
        { memory_value: 'memory value' },
        { preference: 'preference body' },
        { tool_value: 'tool body' },
        { experience: 'experience body' },
        'plain body',
        '  ',
        { id: 'metadata-only', metadata: { content: 'hidden nested body' } },
        { content: ' ', memory: '\t' },
        null,
        { content: { text: 'hidden object body' } },
    ];
    const expected = 'fact\n\ncurrent body\n\nlegacy body\n\ntext body\n\nmemory value\n\npreference body\n\ntool body\n\nexperience body\n\nplain body';
    for (const response of [{ code: 0, results: entries }, { code: 0, data: entries },
        { code: 0, data: { memory_detail_list: entries } }])
        assert.equal(personalSearchContent(response), expected);
    assert.equal(personalSearchContent({ code: 0, data: {
        memory_detail_list: [{ content: 'memory' }],
        preference_detail_list: [{ preference: 'preference' }],
        tool_memory_detail_list: [{ tool_value: 'tool' }],
        skill_detail_list: [{ content: 'skill' }],
    } }), 'memory\n\npreference\n\ntool\n\nskill');
    assert.equal(personalSearchContent({ content: 'direct body', metadata: { content: 'hidden' } }), 'direct body');
    for (const response of [{ code: 0, data: [] }, { code: 0, results: [] },
        { code: 0, data: { memory_detail_list: [{ id: 'no-body' }, { content: '  ' }] } },
        { code: 0, data: { content: '  ' } }])
        assert.equal(personalSearchContent(response), '');
});

test('terminal personal search projects body text while list and show retain their response', async t => {
    const f = await fixture(t);
    const result = await f.post('/api/personal-memory', { command: 'search', input: { query: 'fact' } });
    assert.equal(result.ok, true, JSON.stringify(result));
    assert.deepEqual(result.data, { content: 'personal fact' });
    assert.equal(f.calls[0]?.path, '/api/openmem/v1/search/memory');
    assert.equal(f.calls[0]?.body.conversation_id, 'memos-cli-default');
    for (const [command, input] of [['list', {}], ['show', { memory_id: 'memory' }]] as const) {
        const response = await f.post('/api/personal-memory', { command, input });
        assert.equal(response.ok, true, JSON.stringify(response));
        assert.equal(response.data.data.memory_detail_list[0].id, 'memory');
        assert.deepEqual(response.data.data.memory_detail_list[0].metadata, { private: 'hidden' });
    }
});

test('personal search skips entries without body text and preserves failed results', async t => {
    const f = await fixture(t);
    const { createContext: context } = await f.service.createContext({ agentType: 'qwen-code', nativeSessionId: 'empty',
        cwd: f.directory, event: 'turn-start', turnKey: 'one' });
    f.service.personal.execute = async () => ({ ok: true, status: 'SUCCESS', data: { code: 0,
        data: { memory_detail_list: [{ id: 'hidden', content: '  ', metadata: { text: 'hidden' } }] } }, error: null });
    const terminal = await f.post('/api/personal-memory', { command: 'search', input: { query: 'empty' } });
    assert.deepEqual(terminal.data, { content: '' });
    const host = await f.post('/api/search', { context, query: 'empty' });
    assert.equal(host.status, 'EMPTY');
    assert.deepEqual(host.data, { content: '' });
    const failure = { ok: false, status: 'UNAVAILABLE', data: null, error: { message: 'search failed' } };
    f.service.personal.execute = async () => failure;
    assert.deepEqual(await f.post('/api/personal-memory', { command: 'search', input: { query: 'failed' } }), failure);
});

test('a turn change after a personal write preserves the known receipt without retrying', async t => {
    const f = await fixture(t);
    const identity = { agentType: 'qwen-code', nativeSessionId: 'changing', cwd: f.directory, event: 'turn-start', turnKey: 'one' };
    const { createContext: context } = await f.service.createContext(identity);
    f.service.personal.execute = async () => {
        await f.service.createContext({ ...identity, turnKey: 'two' });
        return { ok: true, status: 'ACCEPTED', data: { code: 0, data: { task_id: 'known-task', success: true } }, error: null };
    };
    const result = await f.post('/api/add', { context, text: 'fact' });
    assert.equal(result.status, 'UNCERTAIN');
    assert.equal(result.data.taskId, 'known-task');
    assert.equal(result.data.response.data.task_id, 'known-task');
});
