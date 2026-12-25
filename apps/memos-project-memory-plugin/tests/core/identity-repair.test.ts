import { test, type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, mkdir, writeFile, rm } from 'node:fs/promises';
import { join } from 'node:path';
import { once } from 'node:events';
import { codexProject, PluginService } from '../helpers/configured-service.ts';
import { createLocalServer } from '../../src/server/http.ts';

async function fixture(t: TestContext) {
    const home = await mkdtemp('/tmp/memos-identity-repair-'), roots = join(home, 'sources');
    await mkdir(roots);
    const service = new PluginService(join(home, 'data'), { home, codexRoots: [roots] });
    service.configure({ apiKey: 'fixture-only' });
    const searches: unknown[] = [];
    service.cloud.call = async (endpoint, input) => {
        if (endpoint === 'get/memory') return { topic_detail_list: [] } as any;
        if (endpoint === 'search/memory') { searches.push(input); return { content: 'PERSONAL\nPROJECT' } as any; }
        throw new Error('unexpected fixture cloud request: ' + endpoint);
    };
    service.store.bindProject('fixture', home, 'fixture-space', service.config.value.baseUrl, 'qwen-code');
    const server = createLocalServer(service); server.listen(0, '127.0.0.1'); await once(server, 'listening');
    const address = server.address(); assert.ok(address && typeof address !== 'string');
    t.after(async () => { await new Promise<void>(resolve => server.close(() => resolve())); await service.stop(); await rm(home, { recursive: true, force: true }); });
    const post = async (path: string, body: unknown, context?: string) => {
        const response = await fetch(`http://127.0.0.1:${address.port}${path}`, { method: 'POST',
            headers: { 'Content-Type': 'application/json', ...(context !== undefined ? { 'x-memos-context': context } : {}) }, body: JSON.stringify(body) });
        assert.equal(response.status, 200);
        return await response.json() as any;
    };
    const open = async (key: string) => {
        const identity = { agentType: 'qwen-code', nativeSessionId: 'session', nativeTurnId: key, cwd: home, event: 'turn-start' as const };
        const { createContext } = await service.createContext(identity), context = await service.event(identity);
        return { token: createContext, identity, ...context };
    };
    return { service, home, roots, post, open, searches };
}

test('admin and account-space HTTP requests enforce their private execution header', async t => {
    const f = await fixture(t), old = await f.open('old');
    await f.open('new');
    let personalCalls = 0;
    t.mock.method(f.service.personal, 'execute', async () => { personalCalls++; return { ok: true, status: 'OK', data: { code: 0, data: [] }, error: null }; });
    const command = { command: 'config set', input: { key: 'defaults.agent_id', value: 'must-not-write' } };
    assert.equal((await f.post('/api/admin', command, old.token)).status, 'CONTEXT_MISSING');
    assert.notEqual(f.service.config.value.personalDefaults?.agent_id, 'must-not-write');
    assert.equal((await f.post('/api/spaces/list', { scope: 'account' }, old.token)).status, 'CONTEXT_MISSING');
    assert.equal(personalCalls, 0);
    assert.equal((await f.post('/api/admin', { command: 'config get', input: { key: 'defaults.agent_id' } })).status, 'OK');
    assert.equal((await f.post('/api/spaces/list', { scope: 'account' })).status, 'OK');
    assert.equal(personalCalls, 1, 'standalone terminal account operations remain available without an execution header');
});

test('admin install rechecks the original turn after its asynchronous connection probe', async t => {
    const f = await fixture(t), old = await f.open('old');
    let installed = 0;
    t.mock.method(f.service.personal, 'probe', async () => { await f.open('new'); return { ok: true, status: 'OK', data: {}, error: null }; });
    t.mock.method(f.service, 'changeAdapter', async () => { installed++; return {} as any; });
    const result = await f.post('/api/admin', { command: 'init', input: { agent: 'qwen-code' } }, old.token);
    assert.equal(result.status, 'CONTEXT_MISSING');
    assert.equal(installed, 0);
});

test('account-space results arriving after the originating turn changes are discarded', async t => {
    const f = await fixture(t), old = await f.open('old');
    let calls = 0;
    t.mock.method(f.service.personal, 'execute', async () => {
        calls++; await f.open('new');
        return { ok: true, status: 'OK', data: { code: 0, data: { list: [{ space_id: 'late-result', space_name: 'Expired' }] } }, error: null };
    });
    const result = await f.post('/api/spaces/list', { scope: 'account' }, old.token);
    assert.equal(result.status, 'CONTEXT_MISSING');
    assert.equal(result.data, null);
    assert.equal(f.service.store.row("SELECT 1 FROM space_names WHERE spaceId='late-result'"), undefined);
    assert.equal(calls, 1);
});

test('external search accepts a token and rejects raw IDs while internal search rejects finished turns', async t => {
    const f = await fixture(t), turn = await f.open('one');
    const ids = { sessionId: turn.sessionId, conversationId: turn.conversationId!, query: 'question' };
    assert.equal((await f.service.search(ids)).status, 'FOUND', 'internal pre-model retrieval keeps its exact structured context');
    const before = f.searches.length;
    assert.equal((await f.post('/api/search', ids)).status, 'CONTEXT_MISSING');
    assert.equal(f.searches.length, before, 'raw external route must not contact cloud');
    assert.equal((await f.post('/api/search', { context: turn.token, query: 'question' })).status, 'FOUND');
    await f.service.event({ ...turn.identity, event: 'turn-end' });
    const completed = f.searches.length;
    assert.equal(f.service.store.validContext(turn.sessionId, turn.conversationId!), false);
    assert.equal((await f.service.search(ids)).status, 'CONTEXT_MISSING');
    assert.equal(f.searches.length, completed);
});

test('Codex exact tool context tolerates consistent prefix copies but rejects conflicting source evidence', async t => {
    const f = await fixture(t);
    const nativeProject = codexProject(f.service.store, f.home, ['native'], 'fixture');
    f.service.store.bindProject('fixture', f.home, 'codex-space', f.service.config.value.baseUrl, 'codex-cli', '', false, nativeProject);
    f.service.store.db.exec("UPDATE agent_capture_periods SET startedAt='2025-01-01T00:00:00.000Z'; UPDATE capture_windows SET startedAt='2025-01-01T00:00:00.000Z'");
    const at = Date.now(), rows = [
        { type: 'session_meta', payload: { id: 'native', cwd: f.home, source: 'cli' } },
        { type: 'event_msg', payload: { type: 'task_started', turn_id: 'one' } },
        { type: 'response_item', payload: { type: 'message', id: 'u1', role: 'user', content: 'one' } },
        { type: 'event_msg', payload: { type: 'task_complete', turn_id: 'one' } },
        { type: 'event_msg', payload: { type: 'task_started', turn_id: 'two' } },
        { type: 'response_item', payload: { type: 'message', id: 'u2', role: 'user', content: 'two' } },
    ].map((value, index) => ({ ...value, timestamp: new Date(at + index).toISOString() }));
    const jsonl = (values: unknown[]) => values.map(row => JSON.stringify(row)).join('\n') + '\n';
    await writeFile(join(f.roots, 'rollout-live.jsonl'), jsonl(rows));
    const identity = { agentType: 'codex-cli', nativeSessionId: 'native', nativeTurnId: 'two' };
    const first = await f.service.bindContext(identity); assert.ok(first.context);
    const copy = join(f.roots, 'rollout-prefix.jsonl');
    await writeFile(copy, jsonl(rows.slice(0, 4)));
    assert.ok(await f.service.codex.toolTurn('native', 'two'));
    assert.ok(await f.service.projectContext(first.context));
    assert.deepEqual(await f.service.bindContext(identity), first);
    assert.equal(await f.service.codex.toolTurn('native', 'one'), undefined);
    const conflict = structuredClone(rows.slice(0, 4));
    (conflict[2]!.payload as any).content = 'different native body';
    await writeFile(copy, jsonl(conflict));
    assert.equal(await f.service.codex.toolTurn('native', 'two'), undefined);
    assert.equal(await f.service.projectContext(first.context), undefined);
});
